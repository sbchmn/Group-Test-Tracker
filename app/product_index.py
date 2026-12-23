"""Public-only candidate query and operator maintenance commands."""

import json
from collections import Counter

import click
from flask.cli import with_appcontext
from sqlalchemy.orm import selectinload

from . import db
from .models import NotificationConfig, ProductIndex, PublicResult, ResultChatState, Tag
from .peptides import AMOUNT, SEED, Catalog, compact, norm

VISIBLE = db.and_(Tag.hidden_from_bots.is_(False), Tag.merged_into_id.is_(None))


def eligible():
    return PublicResult.query.filter_by(publication_status='published').filter(
        db.or_(~PublicResult.tags.any(), PublicResult.tags.any(VISIBLE))
    )


def candidates(cat, names=(), ids=None):
    query = eligible()
    if ids is not None:
        query = query.filter(PublicResult.id.in_(ids))
    if names:
        # Unknown, tag-dependent, changed and newly posted rows always get resolved live.
        query = query.outerjoin(
            ProductIndex,
            db.and_(
                ProductIndex.result_id == PublicResult.id,
                ProductIndex.version == cat.version,
                ProductIndex.title == PublicResult.title,
            ),
        ).filter(db.or_(ProductIndex.name.is_(None), ProductIndex.name.in_(['', *names])))
    return (
        query.options(selectinload(PublicResult.tags.and_(VISIBLE)))
        .order_by(PublicResult.posted_at.desc(), PublicResult.id.desc())
        .populate_existing()
    )


def tags(row):
    return {t.id: t.name for t in row.tags if not t.hidden_from_bots and t.merged_into_id is None}


def inventory(cat, write=False, verbose=False):
    counts = Counter(dict.fromkeys(('resolved', 'ambiguous', 'conflicting', 'unknown'), 0))
    if write:
        ProductIndex.query.delete(synchronize_session=False)
    for row in candidates(cat).yield_per(200):
        names = list(tags(row).values())
        product = cat.record(row.title, names, row.id)
        counts[product['status']] += 1
        if verbose:
            click.echo(json.dumps([row.id, row.title, names, product], ensure_ascii=False))
        if write:
            hits = cat.parse(row.title)['hits']
            stable = (
                row.title
                and len(hits) == 1
                and len(hits[0]['names']) == 1
                and compact(hits[0]['span']) not in cat.scoped
                and not product['components']
                and product['name']
            )
            db.session.add(
                ProductIndex(result_id=row.id, version=cat.version, title=row.title, name=stable or '')
            )
    return dict(counts)


def validate(data, aliases):
    def label(value):
        if not isinstance(value, str) or not compact(value) or len(value) > 100:
            raise ValueError('Expected a nonempty label of up to 100 characters')

    if not isinstance(data, dict) or set(data) - {'products', 'records', 'rules'}:
        raise ValueError('Expected products, records, or rules')
    products = data.get('products', {})
    names = set(SEED['products']) | set(products)
    for name, spec in products.items():
        label(name)
        if not isinstance(spec, dict) or set(spec) - {'aliases', 'codes', 'brands', 'components', 'source'}:
            raise ValueError('Invalid product fields')
        label(spec.get('source'))
        for field in ('aliases', 'codes', 'brands'):
            if not isinstance(spec.get(field, []), list):
                raise ValueError('Expected lists of strings')
            for alias in spec.get(field, []):
                label(alias)
        if 'components' in spec and len(spec['components']) < 2:
            raise ValueError('A blend requires at least two components')
        for component, dose in spec.get('components', {}).items():
            if component not in names or component == name or (dose != '' and not AMOUNT.fullmatch(norm(dose))):
                raise ValueError('Unknown component or invalid strength')
    if not isinstance(data.get('rules', []), list):
        raise ValueError('Expected rules list')
    for rule in data.get('rules', []):
        if set(rule) - {'name', 'alias', 'code', 'vendor', 'source'} or rule['name'] not in names:
            raise ValueError('Invalid alias rule')
        label(rule['alias'])
        label(rule['source'])
        if 'vendor' in rule:
            label(rule['vendor'])
        if not isinstance(rule.get('code', False), bool):
            raise ValueError('Expected boolean code flag')
    cat = Catalog(data, aliases)
    for key, title in cat.overrides.items():
        label(title)
        if not key.isdigit() or not cat.record(title, [])['name']:
            raise ValueError('Expected a result ID and an unambiguous product')
    for mapping in (cat.names, cat.codes):
        for alias, options in mapping.items():
            if len({o[0] for o in options}) > 1:
                click.echo(f'Ambiguous alias {alias} {options}')
    return cat


@click.command('peptide-catalog')
@click.option('--import-file', type=click.File('r'))
@click.option('--replace-local', is_flag=True, help='Restore a complete exported file instead of merging.')
@click.option('--apply', is_flag=True, help='Persist the proposed changes and rebuild the index.')
@click.option('--backfill', is_flag=True)
@click.option('--details', is_flag=True)
@click.option('--preview')
@click.option('--suggestions', is_flag=True)
@click.option('--approve')
@click.option('--reject')
@click.option('--export-file', type=click.File('w'))
@with_appcontext
def peptide_catalog(
    import_file, replace_local, apply, backfill, details, preview, suggestions, approve, reject, export_file
):
    """Inspect public coverage, preview a lookup, or manage local mappings."""
    from .routes import _save_config_value

    config = dict(
        db.session.query(NotificationConfig.key, NotificationConfig.value)
        .filter(NotificationConfig.key.in_(['qa_catalog', 'qa_aliases']))
        .all()
    )
    local = json.loads(config.get('qa_catalog') or '{}')
    if export_file:
        json.dump(local, export_file, indent=2)
    if replace_local:
        if not import_file:
            raise click.UsageError('--replace-local requires --import-file')
        local = {}
    if approve and reject:
        raise click.UsageError('Choose approve or reject')
    if suggestions:
        for state in ResultChatState.query.filter(ResultChatState.key.startswith('suggest:')):
            click.echo(json.dumps([state.key, state.context]))
    try:
        if import_file:
            update = json.load(import_file)
            if not isinstance(update, dict) or set(update) - {'products', 'records', 'rules'}:
                raise ValueError('Expected a local catalog object')
            for section in ('products', 'records'):
                for key, value in update.get(section, {}).items():
                    existing = local.setdefault(section, {})
                    if key in existing and value != existing[key]:
                        click.echo(f'Updating local {section} entry {key}')
                    existing[key] = value
            if not isinstance(update.get('rules', []), list):
                raise ValueError('Expected a list of rules')
            for rule in update.get('rules', []):
                rules = local.setdefault('rules', [])
                if rule not in rules:
                    rules.append(rule)
        if approve or reject:
            key = approve or reject
            state = db.session.get(ResultChatState, key)
            if not key.startswith('suggest:') or not state:
                raise ValueError('Unknown suggestion')
            if approve:
                local.setdefault('rules', []).append(dict(state.context, source='operator approved'))
            db.session.delete(state)
        cat = validate(local, config.get('qa_aliases') or '')
    except (TypeError, ValueError, KeyError, AttributeError) as exc:
        raise click.ClickException(str(exc)) from exc
    if preview:
        click.echo(json.dumps(dict(query=cat.parse(preview), record=cat.record(preview, []))))
    if backfill and (import_file or approve or reject) and not apply:
        raise click.UsageError('Use --apply for changes or --backfill alone')
    if apply:
        _save_config_value('qa_catalog', json.dumps(local))
    click.echo(json.dumps(inventory(cat, apply or backfill, details)))
    if apply or backfill:
        db.session.commit()
