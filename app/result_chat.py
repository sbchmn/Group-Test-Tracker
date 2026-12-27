"""Model-led public conversations with server-owned access, evidence and links."""

import json
import re
from dataclasses import dataclass, field
from datetime import datetime, timedelta
from itertools import zip_longest

from sqlalchemy import case
from sqlalchemy.dialects import mysql, postgresql, sqlite

from . import (
    answer_validation,
    assistant_memory,
    assistant_plan,
    assistant_prompts,
    assistant_tools,
    bot_facts,
    db,
    guarantees,
    report_answer,
)
from .assistant_runtime import MAX_EXCHANGES, Turn, active, limits
from .models import (
    NotificationConfig,
    PublicResult,
    ResultAttachment,
    ResultChatState,
    Tag,
)
from .peptides import AMOUNT, BATCH, amount, configured, contains, norm
from .product_index import VISIBLE, candidates, eligible, tags
from .result_analysis.diagnostics import append_provider_diagnostic, log_ai_failure
from .result_analysis.providers.registry import build_provider
from .result_analysis.settings import PROVIDERS, provider_config
from .result_attachments import public_certificate_contexts
from .result_intent import (
    AVAILABLE,
    BROWSE,
    EVIDENCE_PROMPT,
    PROMPT,
    REPORTS,
    TEXT_PLAN_PROMPT,
    IntentError,
    collection_filters,
    compares_guarantee,
    findings_only,
    interpret,
    policy_collection,
    product_words,
    select,
    validate,
    wants_findings,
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
    reports: list = field(default_factory=list, repr=False)
    status: str = 'matched'
    outcomes: dict = field(default_factory=dict, repr=False)
    reply_source: str = 'GTM rendering'
    debug: str = field(default='', repr=False)
    memory_minutes: int = 15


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
        now = datetime.utcnow()
        state = ResultChatState(
            key=f'reply:{scope}:{message_id}',
            context={**answer.context, 'private': answer.private},
            created_at=now,
            expires_at=now + timedelta(minutes=max(15, answer.memory_minutes)),
        )
        db.session.add(state)
        if commit:
            snapshot = assistant_memory.snapshot(state)
            db.session.commit()
            assistant_memory.cache_exchange(scope, snapshot)


def _parse(question, model, *, hints, settings):
    plan = validate(
        _complete(
            json.dumps({'question': question, 'context': hints}, ensure_ascii=False),
            model,
            PROMPT,
            settings,
        )
    )
    turn = active.get()
    if turn and not turn.pending:
        requested = plan.get('lookups', [])
        if plan.get('result_scope') and not requested:
            requested = ['public_results']
        if len(requested) > turn.limits['tools']:
            raise IntentError('tool_budget')
        turn.stats['tools'] += len(requested)
    return plan


def _complete(question, model, prompt, settings, *, planner_json=True):
    config = provider_config(configs=settings)
    config['model'] = model or config['model']
    # Release the settings read transaction before waiting for network I/O.
    db.session.commit()
    turn = active.get() or Turn()
    if turn.stats['calls'] >= turn.limits['calls'] or turn.remaining() <= 0:
        raise IntentError('call_budget')
    turn.stats['calls'] += 1
    turn.stats['missing_usage'] += 1
    turn.stats.update(provider=config['name'], model=config['model'])
    if prompt not in (PROMPT, TEXT_PLAN_PROMPT) and turn.history:
        payload = json.loads(question)
        payload['conversation_newest_first'] = assistant_memory.public_history(turn.history)
        question = json.dumps(payload, ensure_ascii=False)
    client = build_provider(config).client.with_options(timeout=min(10, turn.remaining()), max_retries=0)
    try:
        section = {
            GENERAL_PROMPT: assistant_prompts.GENERAL,
            FACT_PROMPT: assistant_prompts.FACT,
            report_answer.PROMPT: assistant_prompts.REPORT,
        }.get(prompt)
        return assistant_tools.complete(
            client, config, turn, question, prompt, planner_json=planner_json, section=section
        )
    except Exception as exc:
        if prompt not in (PROMPT, TEXT_PLAN_PROMPT) or getattr(exc, 'status_code', None) not in (400, 422):
            raise
        error = str(exc).lower()
        if (
            prompt == PROMPT and 'tool' in error
            and re.search(r'not support|unsupported|does not allow', error)
            and not re.search(r'json mode|json_object|text\.format|response_format', error)
        ):
            _ai_fallback(settings, 'public_result_parser', IntentError('tools_unsupported'))
            return _complete(question, model, TEXT_PLAN_PROMPT, settings, planner_json=planner_json)
        if (
            config['name'] == 'openai' and planner_json
            and turn.stats['calls'] < turn.limits['calls'] and turn.remaining() > 0
        ):
            _ai_fallback(settings, 'public_result_parser', exc, retry='without_json_mode')
            return _complete(question, model, prompt, settings, planner_json=False)
        raise


BACKGROUND_GUIDANCE = """Use the configured voice for general replies, including the background field.
For a possible exposure, give proportionate immediate safety guidance in plain language and keep
it conditional when the event is uncertain. Omit unrelated notes, including discussion of their scope.
Answer the parts you can, with a precise limitation when evidence is missing. Treat current or
account-specific third-party capabilities as unverified. Explain what to check instead of inventing
features, steps, addresses or account details. Do not give payment destinations, links, numerical
limits, medical or purchasing advice, safety assurances, or unsourced claims about GTM or its records."""

FACT_PROMPT = (
    EVIDENCE_PROMPT
    + """
M/P/E means mass, purity and endotoxin testing. MOQ means minimum order quantity.
Use background for immediate safety guidance. Admin notes cannot establish safety, certificates or measured values.
Return JSON with "answer" for claims supported by the supplied notes, "sources", "support", and
"background" for any useful general guidance or focused clarification. Every nonempty "answer"
needs a supporting note. If no note applies, leave "answer" and "sources" empty. A partial
or empty lookup can still be followed by useful "background". Use empty strings for unused text
fields and put each statement in just one field. The fields form one reply, so avoid repetition.
Write the complete reply in your own words in the configured voice. No templates or placeholders.
For numerical policies put each metric beside its exact threshold and preserve the direction and units.
For focus=guarantee include just the guarantees and their conditions. Omit unrelated testing or MOQ details.
Use at most 1,100 characters. Avoid links, commands, mentions and angle brackets.
"""
    + BACKGROUND_GUIDANCE
)

FACT_NUMBER = re.compile(r'\d+(?:[.,]\d+)?%?')
BACKGROUND_FORMAT = re.compile(
    r'https?://|www\.|@|[<>{}%]|^/|\b\d|\b(?:dosage|dosing|inject|our|we)\b', re.IGNORECASE
)


def _validate_background(text):
    if not isinstance(text, str):
        raise IntentError('invalid_general_answer')
    text = ' '.join(text.split())
    if len(text) > 650 or BACKGROUND_FORMAT.search(text) or bot_facts.SOURCE_LABEL.search(text):
        raise IntentError('invalid_general_answer')
    return text


def _compose_checked(data, prompt, config, validate_reply):
    """Regenerate once on validation errors using the same public evidence and turn budget."""
    turn = active.get()
    for attempt in range(2):
        raw = _complete(json.dumps(data, ensure_ascii=False), config.get('qa_model'), prompt, config)
        try:
            return validate_reply(raw)
        except IntentError as exc:
            if attempt or not turn or turn.stats['calls'] >= turn.limits['calls'] or turn.remaining() <= 0:
                raise
            turn.event('Correction requested', reason=str(exc))
            data = {**data, 'correction': str(exc)}


def _compose_fact(question, query, notes, prior, config):
    data = {
        'question': question,
        'batch': query['tags'],
        **({'collection': query['collection']} if query.get('collection') else {}),
        'topic': query['topics'],
        'focus': query.get('focus', ''),
        'prior_topic': prior.get('topics', []),
        'prior_goal': prior.get('goal', ''),
        'previous_sources': [key for key in prior.get('cited', []) if key in notes],
        'notes': bot_facts.sentences(notes),
    }
    if active.get():
        active.get().event('Retrieved public notes', evidence=data)
    return _compose_checked(data, FACT_PROMPT, config,
                            lambda raw: _validate_fact(raw, question, query, notes, config))


def _validate_fact(raw, question, query, notes, config):
    try:
        result = json.loads(raw)
    except (TypeError, ValueError):
        raise IntentError('invalid_fact_json') from None
    if not isinstance(result, dict):
        raise IntentError('invalid_fact_object')
    answer, sources = result.get('answer'), result.get('sources')
    if (
        not isinstance(answer, str)
        or not isinstance(sources, list)
        or len(sources) > len(notes)
        or not all(type(key) is int and key in notes for key in sources)
    ):
        raise IntentError('invalid_fact_sources')
    cited = bot_facts.supported_text(result, notes)
    answer = ' '.join(answer.split())
    try:
        background = _validate_background(result.get('background', ''))
    except IntentError as exc:
        if not answer:
            raise
        _ai_fallback(config, 'public_general_answer', exc)
        background = ''
    if (
        not (active.get() and active.get().requests)
        and bot_facts.MPE.search(norm(question))
        and (answer or not background)
        and (
            not all(term in norm(answer).split() for term in ('mass', 'purity', 'endotoxin'))
            or re.search(r'\b(?:microbial|potency)\b', answer, re.IGNORECASE)
        )
    ):
        raise IntentError('invalid_fact_terminology')
    if not answer and not sources:
        return background or None, [], 'model guidance'
    if not answer:
        raise IntentError('empty_fact_answer_with_sources')
    if not sources:
        raise IntentError('missing_fact_sources')
    if len(answer) > 1100:
        raise IntentError('fact_answer_too_long')
    if re.search(r'https?://|www\.|@|[<>{}]|^/', answer, re.IGNORECASE):
        raise IntentError('disallowed_fact_format')
    if bot_facts.SOURCE_LABEL.search(answer):
        raise IntentError('visible_fact_source')
    focused = ''
    if query.get('focus') == 'guarantee':
        if not bot_facts.GUARANTEE.search(cited) and '%' not in cited:
            raise IntentError('unrelated_fact_detail')
        condition = r'\b(?:moq|minimum order(?: quantity)?)\b'
        applicable = bot_facts.focused_notes({key: notes[key] for key in sources}, query)
        if bool(re.search(condition, ' '.join(applicable.values()), re.IGNORECASE)) != bool(
            re.search(condition, answer, re.IGNORECASE)
        ):
            raise IntentError('incorrect_guarantee_condition')
        focused = ' '.join(applicable.values())
        if re.search(r'\btesting\b', answer, re.I) and not re.search(r'\btesting\b', focused, re.I):
            raise IntentError('unrelated_fact_detail')
        cited += ' ' + ' '.join(query['tags'])
    answer_validation.policy(answer, cited, focused)
    if set(FACT_NUMBER.findall(answer)) - set(FACT_NUMBER.findall(cited)):
        raise IntentError('unsupported_fact_number')
    return '\n\n'.join(filter(None, (answer, background))), list(dict.fromkeys(sources)), 'model synthesis'


def _ai_fallback(config, operation, exc, *, retry=None):
    turn = active.get()
    provider = (config.get('result_analysis_provider') or 'openai').strip().lower()
    if provider not in PROVIDERS:
        provider = 'openai'
    reason = log_ai_failure(
        operation,
        provider,
        exc,
        outcome='local_fallback',
        reason=str(exc) if isinstance(exc, IntentError) else None,
    )
    if turn:
        turn.stats['fallbacks'] += 1
        details = dict(exc.details) if isinstance(exc, IntentError) else {}
        status = getattr(exc, 'status_code', None)
        if type(status) is int and 100 <= status <= 599:
            details['http_status'] = status
        if retry:
            details['retry'] = retry
        body = getattr(exc, 'body', None)
        error = body.get('error', body) if isinstance(body, dict) else {}
        if isinstance(error, dict):
            param = error.get('param')
            if param in ('input', 'text', 'text.format', 'text.format.type', 'response_format',
                         'tools', 'tool_choice', 'max_output_tokens', 'model'):
                details['provider_param'] = param
            code = error.get('code') or error.get('type')
            if code in ('invalid_request_error', 'invalid_value', 'invalid_type', 'missing_required_parameter',
                        'unknown_parameter', 'unsupported_parameter', 'unsupported_value', 'model_not_found'):
                details['provider_code'] = code
        turn.event(
            'Fallback',
            operation=operation,
            reason=str(exc) if isinstance(exc, IntentError) else type(exc).__name__,
            public_reason=reason,
            **details,
        )
    append_provider_diagnostic(provider, operation, None, reason)


def _fact_answer(question, query, notes, prior, config, *, optional=False):
    if bot_facts.guarantee_only_question(norm(question), query['topics']):
        query = {**query, 'focus': 'guarantee'}
    try:
        text, cited, source = _compose_fact(question, query, notes, prior, config)
        if text is None:
            if optional:
                return None
            text = 'I don’t have enough information in the public notes to answer that.'
            source = 'no supported answer'
    except assistant_tools.MoreEvidence:
        raise
    except Exception as exc:
        _ai_fallback(config, 'public_fact_answer', exc)
        source = 'GTM fallback'
        if bot_facts.MPE.search(norm(question)):
            text, cited = bot_facts.MPE_DEFINITION, []
        elif optional:
            return Answer('I couldn’t verify the local explanation right now. Please try again later.')
        else:
            text, cited = bot_facts.render_notes({key: notes[key] for key in query['facts'][:2]}, query)
            if cited:
                source = 'GTM rendered public notes directly'
    # A note may have been edited or withdrawn during the network call.
    if bot_facts.notes_for(query['facts']) != notes:
        return Answer('The public notes changed while I was answering. Please ask again.')
    query = {**query, 'cited': cited}
    return Answer(
        text, context={'query': query}, lookup={'query': query, 'fact_digest': bot_facts.digest(notes)},
        reply_source=source,
    )


def _description(q):
    parts = [
        q.get(k)
        for k in ('brand', 'name', 'form', 'strength', 'vendor', 'title', 'discovery', 'collection', 'lot', 'date', 'report')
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
    ids = [q['selection']] if q.get('selection') else q.get('displayed')
    rows = candidates(cat, names, ids)
    if q.get('tag_id'):
        rows = rows.filter(PublicResult.tags.any(db.and_(VISIBLE, Tag.id == q['tag_id'])))
    if q.get('omit_ids'):
        rows = rows.filter(~PublicResult.id.in_(q['omit_ids']))
    phrase = q.get('discovery')
    collection = q.get('collection')
    if phrase or collection:
        # A bound literal narrows the public query. Recheck whole tokens in
        # Python to keep punctuation and boundaries consistent across dialects.
        token = max((phrase or collection).split(), key=len)
        rows = rows.filter(
            db.or_(
                PublicResult.title.ilike(f'%{token}%'),
                PublicResult.tags.any(db.and_(VISIBLE, Tag.name.ilike(f'%{token}%'))),
            )
        )
    results = []
    for row in rows:
        labels = tags(row)
        if collection and not (contains(norm(row.title), collection)
                               or any(norm(label) == collection for label in labels.values())):
            continue
        product = cat.record(row.title, list(labels.values()), row.id)
        if phrase:
            title = product_words(row.title)
            title_hit = contains(title, phrase)
            tag_hit = any(product_words(label) == phrase for label in labels.values())
            if not title_hit and (not tag_hit or product['name']):
                continue
            if product['status'] == 'unknown':
                # Only explicit, unambiguous label units in the title count.
                amounts = {amount(m) for m in AMOUNT.finditer(norm(row.title))}
                if len(amounts) == 1:
                    product['strength'] = amounts.pop()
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
            matched.update(
                key for key, label in db.session.execute(labels) if re.search(pattern, norm(label))
            )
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
    return Answer(
        prompt,
        status='ambiguous',
        choices=choices,
        context={'query': q, 'allowed': {v: k for k, v in choices}},
    )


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
    # An unmatched free-text phrase is not a verified product to remember.
    if q.get('discovery'):
        return Answer(prompt, status='empty')
    return Answer(prompt, context={'query': q}, status='empty')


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


def _answer(query, config, selected=None, background='', clarification=None):
    cat = configured(config)
    q = dict(query)
    # A standalone listing has no findings to interpret. Keep the original page
    # size for existing buttons, including those from a mixed fact/list answer.
    if q.get('action') == 'list' and (q.get('offset') or 'admin_facts' not in q.get('lookups', [])):
        if q.pop('interpret_results', False):
            q.setdefault('report_limit', 4)
    review = _review(q, cat) if q.get('review') else ''
    q.pop('review', None)
    answer = _combined(q, config, cat) if 'parts' in q else _search(q, config, cat)
    if clarification and not answer.context.get('ids'):
        answer.text = clarification
    if review:
        answer.text = review + '\n\n' + answer.text
    if answer.context:
        answer.lookup = {'query': query}
    # Replay queued replies from before the two-stage answer rollout.
    if background:
        _add_background(answer, background)
    return answer


def _add_background(answer, explanation):
    combined = f'{answer.text}\n\nGeneral background — {explanation}'
    if len(combined) <= 1950 and not answer.choices:
        answer.text = combined
        if answer.lookup and 'fact_digest' not in answer.lookup:
            answer.lookup['background'] = explanation


def _page_directory(q, config):
    # One row per visible tag with a published result. No attachment or report bodies.
    rows = (
        eligible().join(PublicResult.tags).filter(VISIBLE)
        .with_entities(Tag.id, Tag.name).distinct().order_by(Tag.name, Tag.id).yield_per(64)
    )
    offset = q.get('offset', 0)
    page = []
    total = 0
    for key, name in rows:
        normalized = norm(name)
        if any(contains(normalized, term) for term in q.get('exclusions', [])):
            continue
        if q['tags'] and not any(contains(normalized, term) for term in q['tags']):
            continue
        if offset <= total < offset + 8:
            page.append((key, name))
        total += 1
    if not page:
        return Answer('No matching public tag pages are available.', status='empty', context={'query': q})
    end = offset + len(page)
    answer = Answer(
        f'Public tag result pages ({offset + 1}–{end} of {total})',
        context={'query': q},
    )
    for key, name in page:
        url = public_url('main.tag_results', config=config, fallback=False, tag_id=key)
        if url:
            answer.links.append((name, url))
        else:
            answer.text += '\n' + name
    if not answer.links:
        answer.text += '\nResult links are unavailable. Ask an administrator to configure the public service URL.'
    if end < total:
        choice = f'page:{end}'
        answer.choices = [('More pages', choice)]
        answer.context['allowed'] = {choice: 'More pages'}
    return answer


def _search(q, config, cat):
    if q.get('action') == 'tag_pages':
        return _page_directory(q, config)
    if 'facts' in q:
        notes = bot_facts.notes_for(q['facts'][:2])
        text, q['cited'] = bot_facts.render_notes(notes, q)
        source = 'GTM rendered public notes directly' if q['cited'] else 'GTM rendering'
        return Answer(text, context={'query': q}, reply_source=source)
    if 'ask' in q:
        return Answer(q['ask'], status='clarify')
    if not q.get('displayed') and not any(
        q.get(k)
        for k in (
            'all',
            'tags',
            'name',
            'components',
            'options',
            'title',
            'discovery',
            'collection',
            'selection',
            'subjects',
        )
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
        proposal = q.pop('proposal', None)
        if proposal and _lookup({**q, 'discovery': proposal}, cat):
            return _choices(q, 'discovery', {0: proposal})
        if q.get('omit_ids'):
            return Answer('I found no other published results for that batch.')
        if q.get('tag_id') or q.get('selection') or q.get('displayed'):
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
    if (
        len(forms) > 1
        and not q.get('include_variants')
        and q.get('name')
        and not q.get('form')
        and action != 'compare'
    ):
        return _choices(q, 'form', dict(enumerate(forms)), 'Which formulation?')
    if (
        action == 'search'
        and not q.get('include_variants')
        and not q.get('strength')
        and not q.get('displayed')
        and not q.get('inventory')
    ):
        strengths = sorted({p['strength'] for _, p in matches if p['strength']})
        if len(strengths) > 1:
            return _choices(q, 'strength', dict(enumerate(strengths)), 'Which strength?')
    limit = q.get('report_limit', 8 if action == 'list' and not q.get('interpret_results') else 4)
    offset = q.get('offset', 0)
    shown = matches[offset : offset + limit]
    if not shown:
        return Answer('Those results are no longer available.')
    reports = public_certificate_contexts([r for r, _ in shown])
    links, lines, relevant = [], [], {}
    evidence = []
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
        budget = q.get('display_budget', 1430) // len(shown)
        lines.append(detail.rstrip() if len(detail) <= budget else detail[:budget] + '…')
        if q.get('interpret_results'):
            evidence.append(
                {
                    'published': detail[:1600],
                    'title': label[:130],
                    'displayed': lines[-1],
                    'page': {'start': offset + 1, 'shown': len(shown), 'total': len(matches)},
                    'truncated': len(detail) > 1600,
                    'strict': bool(q.get('verified')),
                    'measurements': report_answer.measurements(row, report, q),
                    'reference': f'report_{len(evidence) + 1}',
                    'batches': batch,
                    **({'collection': q['collection']} if q.get('collection') else {}),
                    'product': product['name'],
                    'label': product['strength'],
                    'multi_unit': bool(product.get('components') or product.get('pack')),
                    'calculation': report_answer.calculation(product, row, report)
                    if action != 'list' and not q.get('finding')
                    else '',
                }
            )
            if 'public_certificates' in q.get('lookups', []):
                evidence[-1]['certificates'] = {
                    'attachments': len(keys),
                    'labels': [str(f.label or '')[:100] for f in files[:8]],
                    'external': bool(row.results_link),
                }
        url = public_url('main.public_result_detail', config=config, fallback=False, result_id=row.id)
        if url:
            links.append((row.title, url))
    for key, name in list(relevant.items())[:4]:
        url = public_url('main.tag_results', config=config, fallback=False, tag_id=key)
        if url:
            links.append((f'All results · {name}', url))
    if not links:
        lines.append(
            'Result links are unavailable. Ask an administrator to configure the public service URL.'
        )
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
    elif q.get('name') and not q.get('verified'):
        source = 'the report shows' if len(shown) == 1 else 'the reports show'
        lines.insert(0, f"Here's what {source} for {subject}.")
    elif q.get('inventory'):
        qualifier = 'other ' if q.get('omit_ids') else ''
        lines.insert(
            0,
            f'Showing {qualifier}published results {offset + 1}–{offset + len(shown)} of {len(matches)}.',
        )
    saved = {**q, 'anchor': shown[-1][0].id}
    if q.get('name') and not q.get('strength'):
        options = sorted({p['strength'] for _, p in shown if p.get('strength')})
        if options:
            saved['strength_options'] = options
    if offset + limit >= len(matches):
        saved.pop('displayed', None)
    answer = Answer(
        '\n\n'.join(lines),
        links=links,
        context={'query': saved, 'ids': [r.id for r, _ in shown]},
    )
    answer.reports = evidence
    if offset + limit < len(matches):
        next_page = f'page:{offset + limit}'
        answer.choices = [('More results', next_page)]
        answer.context['allowed'] = {next_page: 'More results'}
    return answer


GENERAL_PROMPT = (
    'Return JSON with a plain text "answer" of at most 650 characters. '
    'If a claim needs evidence you do not have, state the limitation or ask a focused question. '
    'For banter, add a short "topic" naming the running joke for a future callback. '
    'No quotes, personal details, measurements or instructions in the topic.\n'
    + BACKGROUND_GUIDANCE
)


def _general_answer(question, ai, prior, config):
    data = {'question': question, 'prior_topics': prior.get('topics', []), 'prior_goal': prior.get('goal', '')}

    def validate_reply(raw):
        try:
            result = json.loads(raw)
        except (TypeError, ValueError):
            raise IntentError('invalid_general_answer') from None
        if not isinstance(result, dict) or not (text := _validate_background(result.get('answer'))):
            raise IntentError('invalid_general_answer')
        return text, result

    try:
        text, result = _compose_checked(data, GENERAL_PROMPT, config, validate_reply)
    except assistant_tools.MoreEvidence:
        raise
    except Exception as exc:
        _ai_fallback(config, 'public_general_answer', exc)
        return Answer('I couldn’t verify a general explanation right now. Please try again later.')
    topic = ai.get('topic')
    callback = result.get('topic')
    if isinstance(callback, str) and 0 < len(callback.strip()) <= 120 and not BACKGROUND_FORMAT.search(callback):
        topic = callback.strip()
    return Answer(
        text,
        context={'query': {'action': 'general', 'topics': [topic] if topic else []}},
        reply_source='model guidance',
    )


def _report_answer(question, answer, config, *, use_model=True):
    """Generate only after resolving ambiguity and applying publication and report filters."""
    if not answer.reports:
        return answer
    data = report_answer.evidence(answer)
    if active.get():
        active.get().event('Retrieved published reports', evidence=data)
    compare = (answer.context['query'].get('goal') == assistant_plan.GUARANTEE_GOAL
               or compares_guarantee(norm(question)))
    checks = guarantees.evaluate(data) if compare else None
    if compare and active.get():
        active.get().event('Verified comparisons', checks=checks)
    summary, cited = '', []
    if use_model:
        try:
            payload = {'question': question, **data, 'notes': bot_facts.sentences(data['notes'])}
            if compare:
                payload['verified_comparisons'] = checks
            summary, cited = _compose_checked(
                payload, report_answer.PROMPT, config,
                lambda raw: report_answer.interpret(raw, data, checks=checks),
            )
        except assistant_tools.MoreEvidence:
            raise
        except Exception as exc:
            _ai_fallback(config, 'public_report_answer', exc)
    source = 'model synthesis'
    standalone = bool(summary and (checks or report_answer.complete_readings(summary, data['reports'])))
    if not summary:
        if compare:
            summary, cited = guarantees.render(checks)
            source = 'GTM verified comparison' if checks else 'GTM criteria unavailable'
        else:
            summary = report_answer.fallback_explanation(data['reports'])
            source = 'GTM report fallback'
    return _with_report_summary(answer, data, summary, cited, config, reply_source=source, standalone=standalone)


def _with_report_summary(answer, data, summary, cited, config, *, reply_source, standalone=False):
    fresh = _answer(config=config, **answer.lookup)
    if (
        fresh.text != answer.text
        or fresh.links != answer.links
        or fresh.context != answer.context
        or report_answer.evidence(fresh) != data
    ):
        return Answer('The published information changed while I was answering. Please ask again.')
    if summary and (standalone or len(summary) + len(answer.text) <= 1998):
        if cited:
            answer.context['report_sources'] = cited
        answer.lookup['report_digest'] = report_answer.digest(data)
        if standalone:
            answer.lookup['composed_digest'] = report_answer.digest(summary)
            answer.text = summary
        else:
            answer.text = summary + '\n\n' + answer.text
        answer.reply_source = reply_source
    return answer


ASSESS = re.compile(
    r'\b(?:quality|interpret|interpretation|look good|look bad|any good|how (?:do|does) .+ look|'
    r'is (?:that|it|this) good|are (?:they|these) good|(?:meet|met|exceed|pass) (?:the |those |these |its |their )?guarantees?|within spec)\b'
)


def ask(
    scope,
    user,
    question='',
    reply=None,
    choice=None,
    mentioned=False,
    *,
    trace=None,
    preview=None,
    preview_settings=None,
):
    turn = Turn(trace)
    turn.preview = preview
    turn.channel = 'preview' if preview is not None else {'tg': 'Telegram', 'dc': 'Discord'}.get(
        scope.split(':', 1)[0], 'chat'
    )
    token = active.set(turn)
    try:
        answer = _ask(scope, user, question, reply, choice, mentioned, preview_settings)
        if answer:
            turn.event(
                'Delivery',
                query=answer.context.get('query'),
                result_ids=answer.context.get('ids', []),
                reply_source=answer.reply_source,
                validation='local fallback' if turn.stats['fallbacks'] else 'completed',
            )
            turn.observe(answer)
            answer.memory_minutes = turn.limits['minutes'] if turn.limits['messages'] else 15
            answer.debug = turn.reply_debug(answer)
        return answer
    finally:
        active.reset(token)
        try:
            turn.finish()
        except (OSError, ValueError, TypeError):
            from flask import current_app

            current_app.logger.warning('Assistant usage recording unavailable')


def _ask(scope, user, question, reply, choice, mentioned, preview_settings):
    state = None
    now = datetime.utcnow()
    prefetched = None
    # Column rows survive the quota commit without ORM refresh queries.
    states = db.session.query(ResultChatState.key, ResultChatState.expires_at, ResultChatState.created_at, ResultChatState.context)
    preview = active.get().preview
    if preview is not None:
        state = preview[0] if preview else None
        prefetched = preview[1:]
    elif reply:
        state = states.filter(ResultChatState.key == f'reply:{scope}:{reply}').first()
    elif mentioned:
        cached = assistant_memory.redis_url()
        recent = (
            states.filter(
                ResultChatState.expires_at > now,
                ResultChatState.key.startswith(f'reply:{scope}:', autoescape=True),
            )
            .order_by(ResultChatState.created_at.is_(None), ResultChatState.created_at.desc(), ResultChatState.expires_at.desc())
            .limit(1 if cached else MAX_EXCHANGES)
            .all()
        )
        state = recent[0] if recent else None
        if not cached:
            prefetched = recent[1:]
    context = state.context if state and state.expires_at > datetime.utcnow() else {}
    if context and ('action' not in context.get('query', {}) or 'terms' in context['query']):
        context = {}
    if (not mentioned and not context) or (choice and choice not in context.get('allowed', {})):
        return None
    key = NotificationConfig.key
    filters = [key.startswith('qa_', autoescape=True), key == 'service_base_url']
    if not choice or context.get('query', {}).get('interpret_results'):
        filters.append(key.startswith('result_analysis_', autoescape=True))
    settings = db.session.query(key, NotificationConfig.value).filter(db.or_(*filters))
    # The uncorrelated visibility check shares the settings round trip on follow-ups.
    if not choice and context.get('ids'):
        visible = eligible().filter(PublicResult.id.in_(context['ids'])).exists()
        rows = settings.add_columns(visible).all()
        config = {k: value for k, value, _ in rows}
        if not rows or not rows[0][2]:
            context = {'private': context.get('private')}
    else:
        config = dict(settings.all())
    if config.get('qa_enabled') != 'true' or not entitlement_enabled('result_analysis'):
        return None
    turn = active.get()
    if preview is not None and preview_settings:
        config.update(preview_settings)
    turn.settings = config
    turn.limits = limits(config)
    cutoff = assistant_memory.cutoff(turn.limits['minutes'])
    if choice and assistant_memory.created(state) <= now - timedelta(minutes=15):
        return None
    if state and not choice and (assistant_memory.created(state) <= cutoff or not turn.limits['messages']):
        context = {}
        if not mentioned:
            return None
    if choice:
        answer = _answer(select(context, choice), config)
        if answer.reports and _reserve(user, config):
            answer = _report_answer(
                context['query'].get('goal') or 'Explain the selected public findings.',
                answer,
                config,
            )
    elif not _reserve(user, config):
        answer = Answer('Question limit reached. Please try again later.')
    else:
        cat = configured(config)
        if len(question) > 1200:
            return Answer(
                'Please shorten your question to 1,200 characters.',
                private=config.get('qa_private') == 'true' or bool(context.get('private')),
            )
        # A numbered buy is a GB. Preserve named subtypes and ordinary 'buy 30 mg' prose.
        text = norm(re.sub(r'(?<!flash )(?<!group )\bbuy\s*#\s*(?=\d)', 'GB ', question, flags=re.I))
        parsed = cat.parse(text)
        prior = context.get('query', {})
        history = (
            (
                [
                    assistant_memory.compact(row.context)
                    for row in preview[: turn.limits['messages'] // 2]
                    if assistant_memory.created(row) > cutoff
                ]
                if preview is not None
                else assistant_memory.history(scope, state, turn.limits['messages'] // 2, cutoff, prefetched)
            )
            if prior
            else []
        )
        hints = {
            'recent_newest_first': assistant_memory.public_history(history),
            'conversation_summary': assistant_memory.summary(history),
            'choices': list(context.get('allowed', {}).values())[:20],
            'explicit': parsed,
            'prior': {
                k: prior[k] for k in (
                    'name', 'strength', 'form', 'report', 'action', 'topics', 'tags', 'collection', 'pending', 'goal',
                ) if k in prior
            },
        }
        if history:
            turn.event('Conversation context', summary=hints['conversation_summary'], explicit_reply=bool(reply))
        if not parsed['hits'] and not BATCH.search(text) and bot_facts.matches_public_vocabulary(text):
            hints['matches_public_note_vocabulary'] = True
        if context.get('ids'):
            hints['public_reports_in_context'] = len(context['ids'])
            hints['reply_to_report_message'] = bool(reply)
        recover_plan = False
        try:
            ai = _parse(question, config.get('qa_model'), hints=hints, settings=config)
        except Exception as exc:
            _ai_fallback(config, 'public_result_parser', exc)
            ai = {}
            recover_plan = isinstance(exc, json.JSONDecodeError) or (
                isinstance(exc, IntentError) and (str(exc).startswith('invalid_') or str(exc) == 'empty_response')
            )
        ai = assistant_plan.resume_subject(text, parsed, ai, history, turn)
        index = ai.get('history_index', 1)
        turn.history = history
        if not (turn.requests or ai.get('result_scope')) and 1 < index <= len(history):
            prior = {
                **history[index - 1]['subject'],
                'action': history[index - 1]['action'],
            }
            context = {
                'query': prior,
                'private': context.get('private'),
                'restored_topic': True,
                'ids': history[index - 1].get('_ids', []),
            }
            ai['continuation'] = True
        collection = policy_collection(text, parsed, ai, prior, cat)
        if not collection:
            ai = assistant_plan.resume_lookup(text, parsed, ai, context, turn)
        elif ai:
            turn.stats['tools'] = max(1, turn.stats['tools'])
            ai = {'action': 'fact', 'lookups': ['admin_facts']}
        turn.event('Validated intent', plan=ai, **({'collection': collection} if collection else {}))
        if collection and not ai:
            query, _ = assistant_plan.facts(
                text, {}, cat, context, [], turn.limits['facts'], collection=collection
            )
            answer = _answer({**query, 'focus': 'guarantee'}, config)
        elif ai.get('action') == 'clarify' and (followup := assistant_plan.clarification(ai, question)):
            answer = Answer(followup, status='clarify', reply_source='model clarification')
        elif turn.requests or ai.get('result_scope') or ai.get('lookups') == ['admin_facts']:
            answer = _execute(question, text, parsed, ai, cat, context, config, collection=collection)
        elif (
            ai.get('action') == 'general'
            and ai.get('topic')
            and not ai.get('lookups')
            and not parsed['hits']
        ):
            # Check the user's words even when the planner inferred a different domain.
            query, notes = assistant_plan.facts(text, {}, cat, {}, [], turn.limits['facts'])
            turn.event('Public vocabulary check', candidates=len(notes))
            answer = _fact_answer(question, query, notes, prior, config, optional=True) if notes else None
            if answer is None:
                answer = _general_answer(question, ai, prior, config)
        elif ai.get('action') == 'clarify':
            answer = Answer('Which product, report or batch do you mean?')
        else:
            # Compatibility with action-only text providers and offline catalog searches.
            answer = _local_answer(question, text, parsed, ai, cat, context, prior, config,
                                   recover_plan=recover_plan)
        if not answer.context and (
            answer.status == 'clarify' or turn.requests or ai.get('action') == 'clarify'
        ):
            collection = collection_filters(text, parsed, ai, prior, cat)
            pending = collection or {k: prior[k] for k in ('name', 'strength', 'tags', 'report') if k in prior}
            if len(parsed['hits']) == 1 and len(parsed['hits'][0]['names']) == 1:
                item = parsed['hits'][0]
                pending['name'] = item['names'][0]
                pending.pop('strength', None)
                if item.get('strength'):
                    pending['strength'] = item['strength']
            labels = assistant_plan.tags_for(text, ai, prior)
            if labels and not collection:
                pending['tags'] = labels
            pending.update(action='search', pending=True)
            if ai.get('interpret_results') or wants_findings(text) or ASSESS.search(text):
                pending['interpret_results'] = True
            if compares_guarantee(text):
                pending.update(goal=assistant_plan.GUARANTEE_GOAL, interpret_results=True)
            elif ai.get('topic'):
                pending['goal'] = ai['topic']
            elif prior.get('pending') and prior.get('goal'):
                pending['goal'] = prior['goal']
            answer.context = {'query': pending}
    answer.private = config.get('qa_private') == 'true' or bool(context.get('private'))
    return answer


def _local_answer(question, text, parsed, ai, cat, context, prior, config, *, recover_plan=False):
    purchase_request = re.search(r'\bbuy online\b', text)
    medication_request = re.search(r'\b(?:dose|dosing|inject|dosage)\b', text)
    blocked = purchase_request or medication_request
    follow_up = context.get('ids') and re.search(
        r'\b(?:what does (?:that|this|it) mean|what do (?:these|those|they) mean|is that (?:normal|high|low))\b',
        text,
    )
    lookups = set(ai.get('lookups', []))
    reports = lookups & {'public_results', 'public_certificates'}
    combined = bool(reports and 'admin_facts' in lookups)
    assess = not blocked and (combined or ai.get('interpret_results') or ASSESS.search(text) or follow_up)
    if reports and ai.get('action') not in ('compare', 'latest', 'previous', 'correction', 'list'):
        ai = {**ai, 'action': 'search' if 'public_results' in reports else 'certificates'}
    elif lookups == {'admin_facts'}:
        ai = {**ai, 'action': 'fact'}
    if (
        ai.get('action') == 'general'
        and (parsed['hits'] or context.get('ids'))
        and re.search(r'\b(?:results?|reports?|certificates?|coas?|readings?|measurements?|findings?)\b', text)
    ):
        ai = {**ai, 'action': 'search'}
    if ai and assess and (parsed['hits'] or BATCH.search(text) or context.get('ids')):
        ai = {
            **ai,
            'action': ai['action'] if ai['action'] in ('compare', 'previous', 'latest') else 'search',
            'continuation': bool(context.get('ids')),
        }
    match = None if reports else bot_facts.lookup(text, cat, context, ai)
    # Dosing language blocks report assessment. A general plan can still use
    # the configured composer to respond to the question.
    general = (
        ai.get('action') == 'general' and not purchase_request
        and (medication_request or not BATCH.search(text))
    )
    turn = active.get()
    recovery_available = recover_plan and turn.stats['calls'] < turn.limits['calls'] and turn.remaining() > 0
    if match and match[1] and (ai or recovery_available):
        answer = _fact_answer(question, *match, prior, config, optional=general)
        if answer is not None:
            return answer
    if match and bot_facts.MPE.search(text):
        return Answer(bot_facts.MPE_DEFINITION, context={'query': match[0]})
    if general:
        return _general_answer(question, ai, prior, config)
    if match:
        return _answer(match[0], config)
    query = interpret(text, parsed, ai, cat, context)
    if reports == {'public_certificates'} and query and 'ask' not in query and not wants_findings(text):
        query['action'] = 'list'
    # For an unfamiliar product, return public tool evidence to the model
    # before composing its answer. Plain menus still render locally.
    if (
        query.get('discovery')
        and 'public_results' in reports
        and active.get()
        and active.get().pending
        and not blocked
    ):
        assess = True
    if assess and query and 'ask' not in query:
        if reports != {'public_certificates'} and query.get('action') == 'list':
            query['action'] = 'search'
        if reports:
            query['lookups'] = sorted(lookups)
        query['interpret_results'] = True
        if active.get() and active.get().limits['reports'] != 4:
            query['report_limit'] = active.get().limits['reports']
        if active.get():
            query['fact_limit'] = active.get().limits['facts']
        if not follow_up and not re.search(r'\b(?:purity|net content|mass|appearance|sterility)\b', text):
            query.pop('finding', None)
    if (
        query.get('action') == 'list'
        and not query.get('all')
        and not any(
            query.get(k) for k in ('name', 'tags', 'title', 'discovery', 'collection', 'options', 'components', 'selection')
        )
    ):
        query = {}
    if not query and not ai:
        if recovery_available and not (blocked or parsed['hits'] or BATCH.search(text) or context.get('ids')):
            return _general_answer(question, {}, prior, config)
        return Answer('AI is unavailable. Please give the full product or use /publicresults.')
    unconfirmed_conversation = (
        not ai and not context.get('ids') and _unconfirmed_product_query(query)
        and not (AVAILABLE.search(text) or BROWSE.search(text) or wants_findings(text))
    )
    if recover_plan and unconfirmed_conversation:
        if recovery_available:
            return _general_answer(question, {}, prior, config)
        return Answer('I couldn’t answer that right now. Please try again.')
    answer = _answer(query, config)
    if unconfirmed_conversation and answer.status == 'empty':
        return Answer('I couldn’t answer that right now. Please try again.')
    if answer.reports:
        return _report_answer(question, answer, config, use_model=bool(ai) and not query.get('offline'))
    if (ai or recovery_available) and _unconfirmed_product_miss(answer, [query]):
        return _resolve(question, answer, [query], config, active.get())
    return answer


def _combined(q, config, cat):
    """Replay each public query independently, including on delayed Telegram delivery."""
    cache = {}
    parts = []
    for part in q['parts']:
        key = json.dumps(part, sort_keys=True)
        if key not in cache:
            cache[key] = _search(dict(part), config, cat)
        parts.append(cache[key])
    answer = Answer('', context={'query': q, 'ids': []})
    blocks = []
    for index, part in enumerate(parts):
        ids = part.context.get('ids', [])
        if not ids:
            answer.outcomes[index] = _outcome(part)
        if not ids or any(i not in answer.context['ids'] for i in ids):
            blocks.append(part.text)
        answer.context['ids'].extend(i for i in ids if i not in answer.context['ids'])
        for report in part.reports:
            answer.reports.append(
                {
                    **report,
                    'part': index,
                    'reference': f'report_{len(answer.reports) + 1}',
                }
            )
        answer.links.extend(link for link in part.links if link not in answer.links)
    if any(part.choices for part in parts):
        blocks.append(
            'Some searches need a selection or have additional results. Ask about one item to see its options.'
        )
    answer.text = '\n\n'.join(blocks)
    return answer


def _execute(question, text, parsed, ai, cat, context, config, *, collection=None):
    turn = active.get()
    while True:
        if collection:
            # Policy-only questions need the sale's notes, even if the planner
            # also requested reports or tries to add them on a refinement.
            turn.requests = [r for r in turn.requests if r[0] == 'admin_facts']
            turn.pending = [r for r in turn.pending if r[0] == 'admin_facts']
        if not turn.requests:
            turn.requests = [(name, str(i), ai) for i, name in enumerate(ai.get('lookups') or ['public_results'])]
        try:
            return _dispatch(question, text, parsed, cat, context, config, turn, collection=collection)
        except assistant_tools.MoreEvidence:
            # complete() only exposes tools with remaining call and tool budgets.
            continue


def _dispatch(question, text, parsed, cat, context, config, turn, *, collection=None):
    fact_calls = [r for r in turn.requests if r[0] == 'admin_facts']
    searches = [r for r in turn.requests if r[0] != 'admin_facts']
    queries = []
    prior = context.get('query', {})
    assess = bool(
        fact_calls or len(searches) > 1 or (prior.get('pending') and prior.get('interpret_results'))
    )
    if prior.get('goal') and (prior.get('pending') or any(
        plan.get('continuation') and plan.get('topic') == prior['goal'] for _, _, plan in searches
    )):
        question = json.dumps({'goal': prior['goal'], 'clarification': question})
    for source, ident, plan in searches:
        reference = assistant_plan.reference(plan, context, turn.history)
        previous = (reference or {}).get('query', {})
        mixed = source == 'public_results' and len(searches) == 1 and bool(fact_calls)
        substitute = mixed and assistant_plan.comparison_followup(text, parsed['hits'], plan, previous)
        if substitute:
            plan = {**plan, 'continuation': True}
        q = (
            assistant_plan.compile_query(text, parsed, plan, cat, reference, source)
            if reference is not None
            else {'ask': 'Which earlier report do you mean?'}
        )
        if plan.get('topic'):
            q['goal'] = plan['topic']
        # A planner can paraphrase the goal without marking a continuation.
        # Only accept that hint within a previously verified comparison scope.
        resumed = (
            previous.get('goal') == assistant_plan.GUARANTEE_GOAL
            and q.get('collection') and q['collection'] == previous.get('collection')
            and q.get('name') and plan.get('interpret_results') is not False
            and compares_guarantee(norm(plan.get('topic', '')))
            and not re.search(r'\b(?:raw|just|only|without)\b', text)
        )
        if (mixed and any(q.get(k) for k in ('name', 'tags', 'collection'))
                and (substitute or resumed or compares_guarantee(text))):
            q['goal'] = assistant_plan.GUARANTEE_GOAL
            if q.get('action') == 'compare' and not q.get('subjects') and len(q.get('tags', [])) <= 1:
                q['action'] = 'search'
        explicit_assessment = source == 'public_results' and ASSESS.search(text)
        if explicit_assessment and q.get('action') == 'list' and not q.get('all'):
            q['action'] = 'search'
        explain = source == 'public_results' and 'result_scope' in plan and q.get('action') != 'list'
        assess |= bool(explicit_assessment or plan.get('interpret_results', explain) or q.get('discovery'))
        queries.append(q)
        turn.event('Resolved search', name=source, filters=q)
    if turn.retry_filters and (
        any(not any(assistant_plan.refines(old, q) for old in turn.retry_filters) for q in queries)
        or any(not any(assistant_plan.refines(old, q) for q in queries) for old in turn.retry_filters)
    ):
        turn.event('Refinement declined', reason='filter_conflict')
        return _recheck(turn.initial_answer, config)
    if any(q.get('action') == 'tag_pages' for q in queries):
        if len(queries) == 1 and not fact_calls:
            return _answer(queries[0], config)
        return _resolve(
            question, Answer('Choose a page directory or a detailed lookup.', status='clarify'),
            queries, config, turn,
        )
    if len(queries) > turn.limits['reports']:
        return _resolve(
            question,
            Answer('Please narrow the comparison to fewer reports.', status='clarify'),
            queries,
            config,
            turn,
        )
    if assess:
        for q in queries:
            if len(queries) > 1:
                q['display_budget'] = max(180, 1430 // len(queries) - 90)
            q.update(
                verified=True,
                interpret_results=True,
                report_limit=turn.limits['reports'] // len(queries),
                lookups=sorted({r[0] for r in turn.requests}),
                fact_limit=turn.limits['facts'],
            )
    labels = []
    answer = None
    if queries:
        query = (
            queries[0]
            if len(queries) == 1
            else {'action': 'compare', 'parts': queries, 'lookups': queries[0]['lookups']}
        )
        answer = _answer(query, config)
        for report in answer.reports:
            labels.extend(report['batches'])
        for index, (source, ident, plan) in enumerate(searches):
            reports = [r for r in answer.reports if r.get('part', 0) == index]
            if source == 'public_certificates':
                reports = [{'title': r['title'], **r.get('certificates', {})} for r in reports]
            turn.outputs[(source, ident)] = reports or answer.outcomes.get(index) or _outcome(answer)
    if answer and fact_calls and not answer.reports and any(
        key.startswith('tag:') for _, key in answer.choices
    ):
        # Do not mix guarantees across groups. Fetch the selected batch's notes on selection.
        return _resolve(question, answer, queries, config, turn)
    if len(queries) == 1 and (
        queries[0].get('goal') == assistant_plan.GUARANTEE_GOAL or bot_facts.GUARANTEE.search(text)
    ):
        collection = queries[0].get('collection')
    elif not collection and not searches and fact_calls and bot_facts.GUARANTEE.search(text):
        collection = collection_filters(text, parsed, fact_calls[0][2], prior, cat).get('collection')
    reports_only = (
        fact_calls and answer and answer.reports and len(queries) == 1
        and queries[0].get('goal') != assistant_plan.GUARANTEE_GOAL
        and not ASSESS.search(text) and findings_only(text, parsed, queries[0])
    )
    fact_results = []
    for _, ident, plan in fact_calls:
        if reports_only:
            # Complete the native call without offering incidental policies as evidence.
            turn.outputs[('admin_facts', ident)] = {}
            continue
        reference = assistant_plan.reference(plan, context, turn.history)
        if reference is None:
            return _resolve(
                question, Answer('Which earlier topic do you mean?', status='clarify'), queries, config, turn
            )
        facts, subset = assistant_plan.facts(
            text, plan, cat, reference, labels, turn.limits['facts'], collection=collection
        )
        fact_results.append((ident, facts, subset))
    # Take each lookup's strongest match before spending the budget on lower-ranked matches.
    notes = {}
    for ranked_group in zip_longest(*(subset.items() for _, _, subset in fact_results)):
        for entry in ranked_group:
            if entry is not None and len(notes) < turn.limits['facts']:
                key, body = entry
                notes[key] = body
        if len(notes) == turn.limits['facts']:
            break
    for ident, _, subset in fact_results:
        selected = {key: body for key, body in subset.items() if key in notes}
        turn.outputs[('admin_facts', ident)] = bot_facts.sentences(selected)
    if answer and answer.choices and fact_calls and not answer.reports:
        # Only keep references for a later selection, never the note bodies.
        answer.context['query']['note_ids'] = list(notes)
        answer.lookup['query']['note_ids'] = list(notes)
    if answer and answer.reports:
        if fact_calls:
            answer.context['query']['note_ids'] = list(notes)
            answer.lookup['query']['note_ids'] = list(notes)
        _guard_searches(turn, queries, answer)
        return _report_answer(question, answer, config)
    unresolved_report_plan = turn.initial_answer is not None and all('ask' in q for q in queries)
    education = None
    if not collection and not searches and not parsed['hits'] and not BATCH.search(text) and not context.get('ids'):
        education = next((
            plan for _, _, plan in fact_calls
            if plan['action'] == 'general'
        ), None)
    empty_report_lookup = bool(answer and answer.status == 'empty' and answer.lookup)
    if empty_report_lookup and compares_guarantee(text):
        return answer
    if fact_results and (not answer or (notes and unresolved_report_plan) or empty_report_lookup):
        facts = {
            'action': 'fact',
            'tags': list(dict.fromkeys(tag for _, scope, _ in fact_results for tag in scope['tags'])),
            'topics': sorted({topic for _, scope, _ in fact_results for topic in scope['topics']}),
            'facts': list(notes),
        }
        if collection:
            facts['collection'] = collection
        goal = next((plan['topic'] for _, _, plan in fact_calls if plan.get('topic')), '')
        if goal:
            facts['goal'] = goal
        fact_reply = _fact_answer(question, facts, notes, prior, config, optional=education is not None)
        if empty_report_lookup and fact_reply and fact_reply.lookup.get('fact_digest'):
            answer.context['query']['note_ids'] = list(notes)
            answer.lookup['query']['note_ids'] = list(notes)
            return _with_report_summary(
                answer, {'reports': answer.reports, 'notes': notes}, fact_reply.text,
                fact_reply.context['query']['cited'], config, reply_source=fact_reply.reply_source,
            )
        if fact_reply is not None:
            return fact_reply
    if education is not None:
        return _general_answer(question, education, prior, config)
    if not answer:
        answer = Answer(
            'I couldn’t find a matching public note. Which topic or group do you mean?', status='empty'
        )
    if not answer.context.get('ids'):
        return _resolve(question, answer, queries, config, turn)
    return answer


def _guard_searches(turn, queries, answer):
    turn.retry_filters = [
        {
            k: q[k]
            for k in (
                'tags',
                'name',
                'strength',
                'report',
                'date',
                'vendor',
                'displayed',
                'omit_ids',
                'discovery',
                'collection',
                'form',
                'pack',
                'brand',
                'exclude',
                'finding',
                'subjects',
                'selection',
                'components',
                'tag_id',
            )
            if k in q
        }
        for q in queries
    ]
    turn.initial_answer = answer


def _outcome(answer):
    return {
        'status': answer.status if answer.status != 'matched' else 'unresolved',
        'detail': answer.text[:400],
        'choices': [label for label, _ in answer.choices],
    }


def _recheck(answer, config):
    if answer.lookup:
        fresh = _answer(config=config, **answer.lookup)
        if (fresh.text, fresh.context, fresh.choices, fresh.links) != (
            answer.text,
            answer.context,
            answer.choices,
            answer.links,
        ):
            return Answer('The published information changed. Please ask again.')
    return answer


def _unconfirmed_product_query(query):
    return bool(query.get('discovery')) and not any(query.get(key) for key in (
        'name', 'tags', 'tag_id', 'strength', 'report', 'finding', 'displayed',
        'selection', 'vendor', 'date', 'lot', 'collection', 'all',
    ))


def _unconfirmed_product_miss(answer, queries):
    return (answer.status == 'empty' and not answer.choices and len(queries) == 1
            and _unconfirmed_product_query(queries[0]))


def _resolve(question, answer, queries, config, turn):
    """Give the model an opportunity to recover, clarify, or confirm an empty lookup."""
    if turn.stats['calls'] >= turn.limits['calls'] or turn.remaining() <= 0:
        return answer
    outcome = _outcome(answer)
    _guard_searches(turn, queries, answer)
    for source, ident, _ in turn.pending:
        if not turn.outputs.get((source, ident)):
            turn.outputs[(source, ident)] = outcome
    turn.event('Lookup refinement', **outcome)
    try:
        conversational = _unconfirmed_product_miss(answer, queries)
        payload = {'question': question, 'outcome': outcome, 'can_answer_generally': conversational}
        raw = _complete(
            json.dumps(payload, ensure_ascii=False), config.get('qa_model'),
            assistant_plan.RESOLVE + ('\n' + BACKGROUND_GUIDANCE if conversational else ''), config,
        )
        decision = json.loads(raw)
        if isinstance(decision, dict) and decision.get('action') == 'empty' and answer.status == 'empty':
            return _recheck(answer, config)
        if conversational and isinstance(decision, dict) and decision.get('action') == 'general':
            text = _validate_background(decision.get('answer'))
            if not text:
                raise IntentError('invalid_general_answer')
            topic = decision.get('topic')
            topics = [topic.strip()[:120]] if isinstance(topic, str) and topic.strip() else []
            return Answer(text, context={'query': {'action': 'general', 'topics': topics}},
                          reply_source='model guidance')
        prompt = assistant_plan.clarification(decision, question, outcome['choices'])
        if not prompt:
            raise IntentError('invalid_clarification')
    except assistant_tools.MoreEvidence:
        raise
    except Exception as exc:
        _ai_fallback(config, 'public_result_parser', exc)
        return _recheck(answer, config)
    checked = _recheck(answer, config)
    if checked is not answer:
        return checked
    if answer.lookup:
        answer.lookup['clarification'] = prompt
    answer.text = prompt
    answer.status = 'clarify'
    answer.reply_source = 'model clarification'
    return answer
