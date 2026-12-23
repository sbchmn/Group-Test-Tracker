"""Public result questions. The provider parses text, the app selects and quotes records."""

import json
import re
from dataclasses import dataclass, field
from datetime import datetime, timedelta

from flask import current_app
from sqlalchemy.exc import IntegrityError
from sqlalchemy.orm import load_only, selectinload

from . import db
from .models import NotificationConfig, PublicResult, ResultChatState, Tag
from .result_analysis.providers.registry import build_provider
from .result_analysis.settings import provider_config
from .result_attachments import public_certificate_contexts
from .saas import entitlement_enabled
from .service_urls import public_url

PROMPT = """Parse a question about published lab results into a JSON object only.
Use {"action":"search","terms":["tirzepatide","30 mg"],"tags":["GB #3"]}.
Allowed actions: search, latest, previous, compare, list, unrelated.
Use list for requests for all available reports. Extract only explicit product, strength,
or title keywords into terms. Omit words like purity, findings, test and certificate.
Put full or partial batch names in tags, one per requested batch, including GB numbers.
Treat Tirz 30 as tirzepatide 30 mg. Treat Shed GB# 3 as one batch tag.
For comparisons use common terms and separate tags. Use empty arrays for absent fields.
For follow-ups include only newly requested filters. Never supply findings or URLs."""
ALIASES = {'tirz': 'tirzepatide', 'sema': 'semaglutide', 'reta': 'retatrutide'}
NO_MATCH = 'No matching published results. Try the full tag, compound or strength.'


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
    db.session.execute(db.delete(ResultChatState).where(ResultChatState.expires_at <= now))
    for key, expiry, limit in limits:
        try:
            with db.session.begin_nested():
                db.session.add(ResultChatState(key=key, expires_at=expiry, requests=1))
                db.session.flush()
        except IntegrityError:
            updated = ResultChatState.query.filter(
                ResultChatState.key == key, ResultChatState.requests < limit
            ).update({'requests': ResultChatState.requests + 1})
            if not updated:
                db.session.rollback()
                return False
    db.session.commit()
    return True


def remember(scope, message_id, answer, *, commit=True):
    if message_id and answer.context:
        db.session.add(ResultChatState(key=f'reply:{scope}:{message_id}', context=answer.context,
                                       expires_at=datetime.utcnow() + timedelta(minutes=15)))
        if commit:
            db.session.commit()


def _parse(question, model):
    config = provider_config()
    config['model'] = model or config['model']
    # Release the settings read transaction before waiting for network I/O.
    db.session.commit()
    client = build_provider(config).client.with_options(timeout=10)
    messages = [{'role': 'user', 'content': question}]
    if config['name'] == 'anthropic':
        response = client.messages.create(model=config['model'], system=PROMPT, messages=messages, max_tokens=350)
        raw = response.content[0].text
    elif config['name'] == 'xai':
        response = client.chat.completions.create(
            model=config['model'], messages=[{'role': 'system', 'content': PROMPT}, *messages], max_tokens=350)
        raw = response.choices[0].message.content
    else:
        raw = client.responses.create(model=config['model'], instructions=PROMPT, input=question,
                                      store=False, max_output_tokens=600).output_text
    raw = raw.strip().removeprefix('```json').removeprefix('```').removesuffix('```')
    parsed = json.loads(raw)
    if parsed.get('action') not in ('list', 'search', 'previous', 'latest', 'compare', 'unrelated'):
        raise ValueError('Unexpected action')
    for key in ('terms', 'tags'):
        values = parsed.get(key, [])
        if not isinstance(values, list) or not all(isinstance(v, str) for v in values):
            raise ValueError('Unexpected search filters')
        parsed[key] = [v.strip()[:120] for v in values[:8] if v.strip()]
    return {key: parsed[key] for key in ('action', 'terms', 'tags')}


def _normalize(text, aliases):
    text = re.sub(r'(?<!\d)\.|\.(?!\d)', ' ', text.casefold())
    text = re.sub(r'[^a-z0-9.]+', ' ', text).strip()
    text = re.sub(r'\bgb\s*(\d+)\b', r'gb \1', text)
    text = re.sub(r'(\d)\s*(mg|mcg|ml|iu)\b', r'\1 \2', text)
    # Expand once so aliases cannot recursively rewrite one another.
    pattern = '|'.join(re.escape(short) for short in sorted(aliases, key=len, reverse=True))
    text = re.sub(r'\b(?:' + pattern + r')\b', lambda match: aliases[match.group()], text)
    # Older titles often omit mg, e.g. "Tirz 30 (Endo)".
    for compound in set(aliases.values()):
        text = re.sub(r'(\b' + re.escape(compound) + r'\s+\d+(?:\.\d+)?)\b(?!\.\d|\s+(?:mg|mcg|ml|iu|g)\b)',
                      r'\1 mg', text)
    return ' ' + ' '.join(text.split()) + ' '


def _findings(result, report):
    values = [f"{item.get('name')}: {item['result']}" for item in result.item_results or [] if item.get('result')]
    for file in report['certificate_files']:
        for name, value in report['certificate_findings'].get(file.id, {}).items():
            line = f'{name}: {value}'
            if line not in values:
                values.append(f'{file.label} · {line}')
    if not values:
        values.append('No itemized findings available.')
    return '\n'.join(filter(None, [*values, result.summary]))


def _aliases(config):
    aliases = dict(ALIASES)
    for line in (config.get('qa_aliases') or '').casefold().splitlines():
        if '=' in line:
            short, full = line.split('=', 1)
            aliases[short.strip()] = full.strip()

    return aliases


def _local_query(question, config):
    """Recover explicit batch + product + strength lookups during provider outages."""
    aliases = _aliases(config)
    text = _normalize(question, aliases)
    batches = re.findall(r'\bgb \d+\b', text)
    if len(batches) != 1 or re.search(r'\b(compare|previous|latest|versus|vs)\b', text):
        return None
    products = [name for name in set(aliases.values()) if f' {name} ' in text]
    if len(products) != 1:
        return None
    strength = re.findall(r'\b\d+(?:\.\d+)? (?:mg|mcg|iu)\b', text)
    if len(strength) != 1:
        return None
    # Use published batch names only. Never silently substitute another vendor.
    candidates = (Tag.query.join(PublicResult.tags)
                  .filter(PublicResult.publication_status == 'published', Tag.hidden_from_bots.is_(False))
                  .with_entities(Tag.name).distinct())
    full = [name for name, in candidates if batches[0] in _normalize(name, aliases)
            and _normalize(name, aliases) in text]
    if not full:
        return None
    return {'action': 'search', 'terms': [products[0], strength[0]], 'tags': [max(full, key=len)]}


def _answer(query, config, selected=None):
    # Keep the original filters so a deferred response can be checked without another AI call.
    answer = _search(dict(query), config, selected)
    if answer.context:
        answer.lookup = {'query': query, 'selected': selected}
    return answer


def _search(query, config, selected=None):
    aliases = _aliases(config)

    def normalize(value):
        return _normalize(value, aliases)

    terms = [normalize(term) for term in query['terms']]
    tags = [normalize(tag) for tag in query['tags']]
    action = query['action']
    if action == 'unrelated' or (not terms and not tags and action == 'search'):
        return Answer('Ask me about a published result, compound or batch tag.')
    # The source excludes every unpublished and exclusively hidden record before matching.
    visible = Tag.hidden_from_bots.is_(False)
    rows = (PublicResult.query.filter_by(publication_status='published')
            .filter(db.or_(~PublicResult.tags.any(), PublicResult.tags.any(visible)))
            .options(load_only(PublicResult.id, PublicResult.title, PublicResult.summary, PublicResult.item_results),
                     selectinload(PublicResult.tags.and_(visible)).load_only(Tag.id, Tag.name, Tag.hidden_from_bots))
            .order_by(PublicResult.posted_at.desc(), PublicResult.id.desc()).yield_per(200))
    matches = []
    tag_options = {}
    for row in rows:
        names = {tag.id: tag.name for tag in row.tags if not tag.hidden_from_bots}
        text = normalize(' '.join([row.title, row.summary or '', *names.values(),
                                   *(str(item.get('name', '')) for item in row.item_results or [])]))
        if not all(term in text for term in terms):
            continue
        found = {key: name for key, name in names.items() if any(t in normalize(name) for t in tags)}
        if tags and not found:
            continue
        if selected and selected[0] == 'tag':
            if selected[1] not in found:
                continue
            found = {selected[1]: found[selected[1]]}
        tag_options.update(found)
        matches.append(row)
    if not matches:
        return Answer(NO_MATCH)
    if len(tag_options) > len(tags) and not selected:
        if action == 'compare':
            return Answer('Please use the full batch names for this comparison.')
        return _choices(query, 'tag', tag_options)
    if selected and selected[0] == 'tag':
        query['tags'] = [tag_options[selected[1]]]
    if action == 'previous':
        ids = [row.id for row in matches]
        if query.get('anchor') not in ids:
            return Answer('Please specify the batch or result to go back from.')
        matches = matches[ids.index(query['anchor']) + 1:]
        if not matches:
            return Answer('No earlier published match.')
        matches = matches[:1]
    elif action == 'latest':
        matches = matches[:1]
    elif action == 'compare':
        if len(matches) < 2 or any(not any(t in normalize(name) for name in tag_options.values()) for t in tags):
            return Answer('I need two matching published results to compare. Please check the batch names.')
    elif action != 'list' and len(matches) > 1:
        # Legacy M/P and endotoxin certificates were posted as separate results.
        # Clarify a product variant, never force a choice between its reports.
        strengths = {value for row in matches for value in
                     re.findall(r'\b\d+(?:\.\d+)? (?:mg|mcg|iu)\b', normalize(row.title))}
        if len(strengths) > 1 and not any(re.search(r'\d', term) for term in terms):
            return _choices(query, 'strength', {i: value for i, value in enumerate(sorted(strengths))})

    limit = 8 if action == 'list' else 4
    offset = query.get('offset', 0)
    shown = matches[offset:offset + limit]
    if not shown:
        return Answer(NO_MATCH)
    lines = []
    links = []
    if action == 'list' or len(matches) > limit:
        lines.append(f'Showing {offset + 1}–{offset + len(shown)} of {len(matches)} published results.')
    reports = public_certificate_contexts(shown) if action != 'list' else {}
    for row in shown:
        batches = [tag_options[tag.id] for tag in row.tags if tag.id in tag_options]
        label = ' · '.join([*batches, row.title]) if len(shown) > 1 else row.title
        detail = label[:140]
        if action != 'list':
            findings = _findings(row, reports[row.id])
            size = 1450 // len(shown) - len(detail)
            detail += '\n' + (findings if len(findings) <= size else findings[:size] + '…')
        lines.append(detail)
        url = public_url('main.public_result_detail', config=config, fallback=False, result_id=row.id)
        if url:
            links.append((label, url))
    if not tags and len(shown) == 1:
        tag_options = {tag.id: tag.name for tag in shown[0].tags if not tag.hidden_from_bots}
    for key, name in list(tag_options.items())[:4]:
        url = public_url('main.tag_results', config=config, fallback=False, tag_id=key)
        if url:
            links.append((f'All results · {name}', url))
    if not links:
        lines.append('Result links are unavailable. Ask an administrator to configure the public service URL.')
    query['anchor'] = shown[-1].id
    answer = Answer('\n\n'.join(lines), links=links, context={'query': query})
    if offset + limit < len(matches):
        next_page = f'page:{offset + limit}'
        answer.choices = [('More results', next_page)]
        answer.context['allowed'] = {next_page: 'More results'}
    return answer


def _choices(query, kind, options):
    if len(options) > 20:
        return Answer('Many results match. Please add a batch name, compound or strength.')
    choices = [(name, f'{kind}:{key}') for key, name in options.items()]
    return Answer('Did you mean?', choices=choices, context={'query': query, 'allowed': {v: name for name, v in choices}})


def ask(scope, user, question='', reply=None, choice=None, mentioned=False):
    config = dict(db.session.query(NotificationConfig.key, NotificationConfig.value)
                  .filter(db.or_(NotificationConfig.key.startswith('qa_'),
                                 NotificationConfig.key == 'service_base_url')).all())
    if config.get('qa_enabled') != 'true' or not entitlement_enabled('result_analysis'):
        return None
    state = db.session.get(ResultChatState, f'reply:{scope}:{reply}') if reply else None
    context = state.context if state and state.expires_at > datetime.utcnow() else {}
    if choice:
        if choice not in context.get('allowed', []):
            return None
        kind, key = choice.split(':')
        query = dict(context['query'])
        if kind == 'page':
            query['offset'] = int(key)
            answer = _answer(query, config)
        elif kind == 'strength':
            query['terms'] = [*query['terms'], context['allowed'][choice]]
            answer = _answer(query, config)
        else:
            answer = _answer(query, config, (kind, int(key)))
    elif not mentioned and not context:
        return None
    elif not _reserve(user, config):
        answer = Answer('Question limit reached. Please try again later.')
    else:
        try:
            query = _parse(question[:1200], config.get('qa_model'))
        except Exception as exc:
            current_app.logger.warning('Public result question failed (%s)', type(exc).__name__)
            query = _local_query(question[:1200], config)
        if query is None:
            answer = Answer('I could not process that question. Use /publicresults to browse.')
        else:
            previous = context.get('query', {})
            if previous and query['action'] != 'unrelated':
                for key in ('tags', 'terms', 'anchor'):
                    if not query.get(key) and key in previous:
                        query[key] = previous[key]
            answer = _answer(query, config)
    answer.private = config.get('qa_private') == 'true'
    return answer
