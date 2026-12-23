"""Public result questions. The provider parses text, the app selects and quotes records."""

import json
import re
from dataclasses import dataclass, field
from datetime import datetime, timedelta

from flask import current_app
from sqlalchemy import case
from sqlalchemy.dialects import mysql, postgresql, sqlite

from . import bot_facts, db
from .models import NotificationConfig, PublicResult, ResultAttachment, ResultChatState
from .peptides import AMOUNT, BATCH, amount, configured, contains, norm
from .product_index import candidates, eligible, tags
from .result_analysis.providers.registry import build_provider
from .result_analysis.diagnostics import append_provider_diagnostic
from .result_analysis.settings import PROVIDERS, ProviderConfigurationError, provider_config
from .result_attachments import public_certificate_contexts
from .result_intent import (
    IntentError,
    PROMPT,
    REPORTS,
    interpret,
    select,
    validate,
)
from .saas import entitlement_enabled
from .service_urls import public_url


@dataclass
class Answer:
    text: str
    choices: list = field(default_factory=list)
    links: list = field(default_factory=list)
    context: dict = field(default_factory=dict)
    private: bool = False
    lookup: dict = field(default_factory=dict)


def _reserve(user, config):
    now = datetime.utcnow()
    minute = now.replace(second=0, microsecond=0)
    day = minute.replace(hour=0, minute=0)
    limits = [
        (f'day:{day.date()}', day + timedelta(days=1), int(config.get('qa_daily') or 500)),
        (f'min:{minute}:{user}', minute + timedelta(minutes=1), int(config.get('qa_minute') or 5)),
    ]
    # Both counters succeed or roll back together. Always lock the day first.
    table = ResultChatState.__table__
    rows = [dict(key=key, expires_at=expiry, requests=1) for key, expiry, _ in limits]
    day_key, _, daily = limits[0]
    ceiling = case((table.c.key == day_key, daily), else_=limits[1][2])
    dialect = db.engine.dialect.name
    if dialect in ('mysql', 'mariadb'):
        # MySQL reports matched rows even for no-op updates. Check both values
        # while we still hold their write locks, then undo any overshoot.
        stmt = mysql.insert(table).values(rows)
        db.session.execute(stmt.on_duplicate_key_update(requests=table.c.requests + 1))
        exceeded = db.select(table.c.key).where(
            table.c.key.in_([key for key, _, _ in limits]), table.c.requests > ceiling
        )
        allowed = db.session.scalar(exceeded) is None
    else:
        driver = postgresql if dialect == 'postgresql' else sqlite
        stmt = (
            driver.insert(table)
            .values(rows)
            .on_conflict_do_update(
                index_elements=[table.c.key],
                set_={'requests': table.c.requests + 1},
                where=table.c.requests < ceiling,
            )
        )
        allowed = db.session.execute(stmt).rowcount == len(rows)
    if not allowed:
        db.session.rollback()
        return False
    db.session.commit()
    return True


def remember(scope, message_id, answer, *, commit=True):
    if message_id and answer.context:
        db.session.add(
            ResultChatState(
                key=f'reply:{scope}:{message_id}',
                context={**answer.context, 'private': answer.private},
                expires_at=datetime.utcnow() + timedelta(minutes=15),
            )
        )
        if commit:
            db.session.commit()


def _parse(question, model, *, hints, settings):
    prompt = PROMPT + json.dumps(hints)
    config = provider_config(configs=settings)
    config['model'] = model or config['model']
    # Release the settings read transaction before waiting for network I/O.
    db.session.commit()
    client = build_provider(config).client.with_options(timeout=10)
    messages = [{'role': 'user', 'content': question}]
    if config['name'] == 'anthropic':
        response = client.messages.create(
            model=config['model'], system=prompt, messages=messages, max_tokens=650
        )
        raw = response.content[0].text
    elif config['name'] == 'xai':
        response = client.chat.completions.create(
            model=config['model'], messages=[{'role': 'system', 'content': prompt}, *messages], max_tokens=650
        )
        raw = response.choices[0].message.content
    else:
        raw = client.responses.create(
            model=config['model'], instructions=prompt, input=question, store=False, max_output_tokens=600
        ).output_text
    return validate(raw)


def _description(q):
    parts = [
        q.get(k) for k in ('brand', 'name', 'form', 'strength', 'vendor', 'title', 'lot', 'date', 'report')
    ]
    parts.extend(q.get('tags', []))
    if q.get('pack'):
        parts.append(q['pack'] + ' vials')
    if q.get('components'):
        parts.extend(q['components'])
    if q.get('contains'):
        parts.insert(0, 'blends containing')
    return ' · '.join(filter(None, parts)) or 'published reports'


def _matches(q, product, row, names):
    if q.get('selection') and row.id != q['selection']:
        return False
    if product['status'] == 'ambiguous' and not q.get('all'):
        return False
    text = norm(' '.join([row.title, *names.values()]))
    if any(q.get(k) and not contains(text, q[k]) for k in ('vendor', 'lot', 'title', 'date')):
        return False
    if q.get('tag_id') and (q['tag_id'] not in names or norm(names[q['tag_id']]) not in q['tags']):
        return False
    if q.get('tags') and not any(contains(norm(n), t) for n in names.values() for t in q['tags']):
        return False
    if product['name'] in q.get('exclude', []):
        return False
    if q.get('components'):
        if product['components'].keys() != q['components'].keys():
            return False
        for key, dose in q['components'].items():
            if dose and amount(AMOUNT.fullmatch(norm(product['components'][key]))) != dose:
                return False
    elif q.get('contains'):
        if q['name'] not in product['components']:
            return False
        return (
            not q.get('strength')
            or amount(AMOUNT.fullmatch(norm(product['components'][q['name']]))) == q['strength']
        )
    elif q.get('name') and q['name'] != product['name']:
        return False
    return all(not q.get(k) or q[k] == product[k] for k in ('strength', 'brand', 'form', 'pack'))


def _lookup(q, cat):
    names = [q['name']] if q.get('name') and not q.get('contains') else []
    rows = candidates(cat, names, [q['selection']] if q.get('selection') else None)
    results = []
    for row in rows:
        labels = tags(row)
        product = cat.record(row.title, list(labels.values()), row.id)
        if _matches(q, product, row, labels):
            results.append((row, product))
    if q.get('report'):
        pattern = REPORTS[q['report']]
        # Fetch only labels for records that cannot be classified by title.
        unknown = [r.id for r, _ in results if not re.search(pattern, norm(r.title))]
        matched = set()
        if unknown:
            labels = db.select(ResultAttachment.public_result_id, ResultAttachment.label).where(
                ResultAttachment.public_result_id.in_(unknown),
                ResultAttachment.group_test_id.is_(None),
                ResultAttachment.removed_at.is_(None),
            )
            matched.update(key for key, label in db.session.execute(labels) if re.search(pattern, norm(label)))
        results = [(r, p) for r, p in results if r.id in matched or re.search(pattern, norm(r.title))]
    return results


def _findings(row, report, q):
    key = q.get('finding')
    items = [(i.get('name', ''), i['result']) for i in row.item_results or [] if i.get('result') is not None]
    lines = [f'{name}: {value}' for name, value in items if not key or contains(norm(name), key)]
    for file in report['certificate_files']:
        for name, value in report['certificate_findings'].get(file.id, {}).items():
            if key and not contains(norm(name), key):
                continue
            line = f'{name}: {value}'
            if line not in lines:
                lines.append(f'{file.label} · {line}')
    if not lines:
        lines.append(f'No published {key or "itemized findings"} available.')
    if row.summary and not key:
        lines.append(row.summary)
    return '\n'.join(lines)


def _choices(q, kind, options, prompt='Did you mean one of these?'):
    if len(options) > 20:
        return Answer('Please narrow that down by batch, compound or strength.')
    if q.get('offline'):
        prompt += ' AI is unavailable. You can also browse /publicresults.'
    choices = [(value, f'{kind}:{key}') for key, value in options.items()]
    return Answer(prompt, choices=choices, context={'query': q, 'allowed': {v: k for k, v in choices}})


def _missing(q, cat):
    labels = {'strength': 'Any strength', 'tags': 'All batches', 'report': 'All report types'}
    prompt = f'I found no published results for {_description(q)}.'
    for key in ('strength', 'tags', 'report'):
        if q.get(key) and q.get('name'):
            broader = dict(q)
            broader.pop(key)
            if key == 'tags':
                broader.pop('tag_id', None)
            if _lookup(broader, cat):
                return _choices(q, 'drop', {key: labels[key]}, prompt)
    return Answer(prompt, context={'query': q})


def _review(q, cat):
    for row in candidates(cat, ids=q['review']):
        labels = tags(row)
        product = cat.record(row.title, list(labels.values()), row.id)
        if q.get('name') and product['name'] and q['name'] != product['name']:
            evidence = [
                name
                for name in labels.values()
                if any(q['name'] in h['names'] for h in cat.parse(name)['hits'])
            ]
            tag = f' It also carries the {evidence[0]} tag.' if evidence else ''
            return f"You're right. {row.title} identifies {_description(product)}.{tag} I excluded it."
    return 'I rechecked the published reports and couldn’t verify a product mismatch.'


def _answer(query, config, selected=None):
    cat = configured(config)
    q = dict(query)
    review = _review(q, cat) if q.get('review') else ''
    q.pop('review', None)
    answer = _search(q, config, cat)
    if review:
        answer.text = review + '\n\n' + answer.text
    if answer.context:
        answer.lookup = {'query': query}
    return answer


def _search(q, config, cat):
    if 'facts' in q:
        return Answer(bot_facts.render(q['facts'], q.get('topics', [])), context={'query': q})
    if 'ask' in q:
        return Answer(q['ask'])
    if not any(
        q.get(k) for k in ('all', 'tags', 'name', 'components', 'options', 'title', 'selection', 'subjects')
    ):
        return Answer('Which published result, compound or batch do you mean?')
    for option_field, key in [('options', 'name'), ('vendor_options', 'vendor')]:
        if option_field in q:
            options = [n for n in q[option_field] if _lookup({**q, key: n}, cat)]
            if options:
                return _choices(q, key, dict(enumerate(options)))
            return Answer(
                'I found no published matches for those filters. Which full product name did you mean?'
            )
    action = q['action']
    if action == 'compare':
        subjects = q.get('subjects') or [{'tags': [t]} for t in q.get('tags', [])]
        if not 2 <= len(subjects) <= 4:
            return Answer('Which two products or batches should I compare?')
        matches = []
        for index, subject in enumerate(subjects):
            part = {**q, **subject}
            if q.get('subjects') and len(q.get('tags', [])) == len(subjects):
                part['tags'] = [q['tags'][index]]
            group = _lookup(part, cat)
            if not group:
                return Answer(f'I found no published match for {_description(part)} to compare.')
            matches.extend(group)
        if len({r.id for r, _ in matches}) != len(matches) or len(matches) > 4:
            return Answer('Please specify distinct products, strengths or batches to compare.')
    else:
        matches = _lookup(q, cat)
    if not matches:
        if q.get('tag_id') or q.get('selection'):
            return Answer('That selection is no longer available. Please ask again.')
        return _missing(q, cat)
    batches = {
        i: n
        for row, _ in matches
        for i, n in tags(row).items()
        if any(contains(norm(n), t) for t in q.get('tags', []))
    }
    if action == 'compare' and len(batches) > len(q.get('tags', [])):
        return Answer('Which full batch names should I compare?')
    if len(batches) > len(q.get('tags', [])) and not q.get('tag_id'):
        return _choices(q, 'tag', batches)
    if action == 'previous':
        ids = [r.id for r, _ in matches]
        if q.get('anchor') not in ids:
            return Answer('Which report should I start from?')
        matches = matches[ids.index(q['anchor']) + 1 :]
        if not matches:
            return Answer('No earlier published match.')
    if action in ('latest', 'previous'):
        matches = matches[:1]
    forms = sorted({p['form'] for _, p in matches if p['form']})
    if len(forms) > 1 and q.get('name') and not q.get('form') and action != 'compare':
        return _choices(q, 'form', dict(enumerate(forms)), 'Which formulation?')
    if action == 'search' and not q.get('strength'):
        strengths = sorted({p['strength'] for _, p in matches if p['strength']})
        if len(strengths) > 1:
            return _choices(q, 'strength', dict(enumerate(strengths)), 'Which strength?')
    limit = 8 if action == 'list' else 4
    offset = q.get('offset', 0)
    shown = matches[offset : offset + limit]
    if not shown:
        return Answer('Those results are no longer available.')
    reports = public_certificate_contexts([r for r, _ in shown])
    links, lines, relevant = [], [], {}
    count = external = 0
    for row, product in shown:
        report = reports[row.id]
        files = report['certificate_files']
        report_type = q.get('report')
        if report_type:
            labeled = [f for f in files if re.search(REPORTS[report_type], norm(f.label))]
            if labeled:
                files = labeled
                report['certificate_files'] = files
        keys = {f.storage_key for f in files}
        if row.results_image_key and (not report_type or not files):
            keys.add(row.results_image_key)
        count += len(keys)
        external += int(bool(row.results_link and not keys))
        batch = []
        for i, n in sorted(tags(row).items()):
            if i in batches or (not batches and BATCH.search(norm(n))):
                batch.append(n)
                relevant[i] = n
        label = ' · '.join([*batch, row.title])
        detail = label[:130]
        if action != 'list':
            if action == 'compare':
                detail += '\n' + _description(product)
            detail += '\n' + _findings(row, report, q)
        elif files:
            detail += '\n' + ', '.join(
                f.label for f in files if norm(f.label.removesuffix('.pdf')) != norm(row.title)
            )
        elif not keys:
            detail += '\nExternal report only' if row.results_link else '\nNo certificate attached'
        budget = 1430 // len(shown)
        lines.append(detail.rstrip() if len(detail) <= budget else detail[:budget] + '…')
        url = public_url('main.public_result_detail', config=config, fallback=False, result_id=row.id)
        if url:
            links.append((row.title, url))
    for key, name in list(relevant.items())[:4]:
        url = public_url('main.tag_results', config=config, fallback=False, tag_id=key)
        if url:
            links.append((f'All results · {name}', url))
    if not links:
        lines.append('Result links are unavailable. Ask an administrator to configure the public service URL.')
    # Batch and sale qualifiers are already shown on each report.
    subject = ' '.join(filter(None, [q.get('brand'), q.get('name'), q.get('form')]))
    if q.get('contains'):
        subject = 'blends containing ' + subject
    if subject and q.get('strength'):
        subject += ' labeled ' + q['strength']
    subject = subject or _description(q)
    if action == 'list':
        noun = 'certificate' if count == 1 else 'certificates'
        scope = ' on this page' if len(shown) < len(matches) else ''
        header = f'I found {count or "no attached"} {noun}{scope} for {subject}'
        if external:
            header += f', {external} external only'
        if q.get('all') or len(shown) < len(matches):
            header += f' (results {offset + 1}–{offset + len(shown)} of {len(matches)})'
        lines.insert(0, header + '.')
    elif action == 'compare':
        lines.insert(0, 'Here are the published readings by report.')
    elif q.get('name'):
        source = 'the report shows' if len(shown) == 1 else 'the reports show'
        lines.insert(0, f"Here's what {source} for {subject}.")
    saved = {**q, 'anchor': shown[-1][0].id}
    answer = Answer('\n\n'.join(lines), links=links, context={'query': saved, 'ids': [r.id for r, _ in shown]})
    if offset + limit < len(matches):
        next_page = f'page:{offset + limit}'
        answer.choices = [('More results', next_page)]
        answer.context['allowed'] = {next_page: 'More results'}
    return answer


def ask(scope, user, question='', reply=None, choice=None, mentioned=False):
    state = None
    now = datetime.utcnow()
    if reply:
        state = db.session.get(ResultChatState, f'reply:{scope}:{reply}')
    elif mentioned:
        state = (
            ResultChatState.query.filter(
                ResultChatState.expires_at > now,
                ResultChatState.key.startswith(f'reply:{scope}:', autoescape=True),
            )
            .order_by(ResultChatState.expires_at.desc())
            .first()
        )
    context = state.context if state and state.expires_at > datetime.utcnow() else {}
    if context and ('action' not in context.get('query', {}) or 'terms' in context['query']):
        context = {}
    if (not mentioned and not context) or (choice and choice not in context.get('allowed', {})):
        return None
    key = NotificationConfig.key
    filters = [key.startswith('qa_', autoescape=True), key == 'service_base_url']
    if not choice:
        filters.append(key.startswith('result_analysis_', autoescape=True))
    config = dict(db.session.query(key, NotificationConfig.value).filter(db.or_(*filters)).all())
    if config.get('qa_enabled') != 'true' or not entitlement_enabled('result_analysis'):
        return None
    if choice:
        answer = _answer(select(context, choice), config)
    elif not _reserve(user, config):
        answer = Answer('Question limit reached. Please try again later.')
    else:
        cat = configured(config)
        if len(question) > 1200:
            return Answer(
                'Please shorten your question to 1,200 characters.',
                private=config.get('qa_private') == 'true' or bool(context.get('private')),
            )
        text = norm(question)
        parsed = cat.parse(text)
        prior = context.get('query', {})
        if (
            prior
            and context.get('ids')
            and not db.session.scalar(eligible().filter(PublicResult.id.in_(context['ids'])).exists().select())
        ):
            prior = {}
        hints = {
            'explicit': parsed,
            'prior': {
                k: prior[k] for k in ('name', 'strength', 'form', 'report', 'action', 'topics') if k in prior
            },
        }
        try:
            ai = _parse(question, config.get('qa_model'), hints=hints, settings=config)
        except Exception as exc:
            provider = (config.get('result_analysis_provider') or 'openai').strip().lower()
            if provider not in PROVIDERS:
                provider = 'openai'
            if isinstance(exc, ProviderConfigurationError):
                reason = exc.reason
            elif isinstance(exc, IntentError):
                reason = str(exc)
            elif isinstance(exc, TimeoutError):
                reason = 'timeout'
            else:
                reason = 'provider_error'
            # Never send the original exception, completion or chat text to diagnostics.
            current_app.logger.warning(
                'Public result parser fallback provider=%s reason=%s type=%s',
                provider,
                reason,
                type(exc).__name__,
            )
            append_provider_diagnostic(provider, 'public_result_parser', None, reason)
            ai = {}
        query = bot_facts.lookup(text, cat, context, ai)
        if query is None:
            query = interpret(text, parsed, ai, cat, context)
        if (
            query.get('action') == 'list'
            and not query.get('all')
            and not any(query.get(k) for k in ('name', 'tags', 'title', 'options', 'components', 'selection'))
        ):
            query = {}
        if not query and not ai:
            answer = Answer('AI is unavailable. Please give the full product or use /publicresults.')
        else:
            answer = _answer(query, config)
    answer.private = config.get('qa_private') == 'true' or bool(context.get('private'))
    return answer
