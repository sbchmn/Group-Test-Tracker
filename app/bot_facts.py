"""Only explicit admin commands write knowledge. Answer from current notes, expanding common abbreviations locally."""

import json
import re
from hashlib import sha256

from sqlalchemy.exc import IntegrityError

from . import db
from .models import BotFactTerm, PublicBotFact, User
from .peptides import BATCH, norm

HELP = (
    'Use /learn followed by a fact safe to publish in every enabled chat on both platforms. '
    'On Telegram, reply /learn to a message or forwarded copy. '
    'Use /learn list or /learn forget ID to review or withdraw a fact.'
)
DENIED = 'Only a linked, active application administrator can manage public bot facts.'


def manage(platform, sender, instruction, *, source=False, check_group_admin=None):
    identity = {'tg': User.telegram_user_id, 'dc': User.discord_user_id}[platform]
    admin = User.query.filter(
        identity == str(sender), User.is_active.is_(True), User.is_admin.is_(True)
    ).first()
    body = ' '.join((instruction or '').split())
    if not sender:
        return DENIED
    if not admin:
        if check_group_admin is None:
            return DENIED
        if not check_group_admin():
            return 'Only a group admin or a linked, active GTM admin can teach public facts.'
        if not source and (not body or re.match(r'^(?:list|forget|help)\b', body, re.IGNORECASE)):
            return (
                'Use /learn with public text or select a message to teach both bots. '
                'Listing and withdrawing facts requires a linked GTM admin.'
            )
    # Selected messages are literal data, never management instructions.
    if source or not admin:
        return _publish_authorized(admin, body)
    active = PublicBotFact.query
    if not body or body.casefold() == 'help':
        return HELP
    if match := re.fullmatch(r'list(?: ([1-9]\d{0,6}))?', body, re.I):
        page = int(match[1] or 1)
        rows = active.order_by(PublicBotFact.id.desc()).offset((page - 1) * 2).limit(3).all()
        lines = [f'#{r.id} · {r.body}' for r in rows[:2]]
        if len(rows) > 2:
            lines.append(f'Next page — /learn list {page + 1}')
        return '\n\n'.join(lines) or 'No public facts on this page.'
    if match := re.fullmatch(r'forget #?(\d{1,9})', body, re.I):
        row = active.filter_by(id=int(match[1])).first()
        if not row:
            return 'That fact is no longer available.'
        remove(row)
        db.session.commit()
        return f'Withdrew fact #{row.id} from both bots.'
    if re.match(r'^(?:list|forget|help)\b', body, re.I):
        return HELP
    return publish(admin, body)


def remove(row):
    db.session.execute(db.delete(BotFactTerm).where(BotFactTerm.fact_id == row.id))
    db.session.delete(row)


def publish(admin, body, row=None):
    if not admin.is_active or not admin.is_admin:
        return DENIED
    return _publish_authorized(admin, body, row)


def _publish_authorized(admin, body, row=None):
    body = ' '.join(body.split())
    author_id = admin.id if admin else None
    if not body or len(body) > 600 or re.search(r'https?://|www\.|@|<[#&!]|^/', body, re.I):
        return 'Please supply a public fact of up to 600 characters without links, commands or mentions.'
    digest = sha256(body.casefold().encode()).hexdigest()
    existing = PublicBotFact.query.filter_by(fingerprint=digest).first()
    if existing and (row is None or existing.id != row.id):
        return f'Fact #{existing.id} is already public.'
    fact = row or PublicBotFact(created_by=author_id)
    fact.body = body
    fact.fingerprint = digest
    fact.updated_by = author_id
    db.session.add(fact)
    try:
        db.session.flush()
        if row is not None:
            db.session.execute(db.delete(BotFactTerm).where(BotFactTerm.fact_id == fact.id))
        keys = _index_terms(norm(body))
        if keys:
            db.session.execute(db.insert(BotFactTerm), [dict(term=t, fact_id=fact.id) for t in keys])
        db.session.commit()
    except IntegrityError:
        db.session.rollback()
        return 'That fact was already submitted.'
    confirmation = f'Published fact #{fact.id} for both bots.'
    return confirmation + (f' To withdraw it, use /learn forget {fact.id}.' if admin else '')


GUARANTEE = re.compile(r'\b(?:guarantees?|guaranteed|promised|thresholds?)\b', re.I)
SOURCE_LABEL = re.compile(r'\b(?:admin\s+)?(?:notes?|sources?|facts?)\s*#\s*\d+', re.I)
MPE = re.compile(r'\bm\s*/?\s*p\s*/?\s*e\b')
MPE_DEFINITION = 'M/P/E means mass, purity and endotoxin testing.'
TOPICS = {
    'origin': r'\b(?:start(?:ed)?|founded|founding|history|origins?|began|begin|originally|created|formed)\b',
    'moq': r'\b(?:qualif(?:ied|y)|moq|minimum order(?: quantity)?|met the minimum|reached the minimum)\b',
    'coverage': r'\b(?:m/p/e|tests? (?:were|did|included|covered|performed|ran)|testing (?:was|did|included|on|for|performed)|tested for|mass (?:and )?purity (?:and )?endotoxin)\b',
}
STOP = set(
    'about have that what where which when were were why does did are how can who the for from with and tell '
    'please been was there this those them their has had any fact facts know remember admin group items '
    'reached reach minimum order quantity'.split()
)
LAB = re.compile(
    r'\b(?:purity|mass|value|reading|measured|results?|certificates?|coas?|net content|turn out|links?)\b'
)


def tokens(text):
    return {word for word in re.findall(r'[a-z0-9]+', text) if len(word) > 2 and word not in STOP}


def _index_terms(text):
    keys = {'word:' + token[:70] for token in tokens(text)}
    text = MPE.sub('m/p/e', text)
    keys.update('gb:' + batch[:70] for batch in BATCH.findall(text))
    keys.update('topic:' + topic for topic, pattern in TOPICS.items() if re.search(pattern, text))
    # Literal first letters survive alias changes without reindexing every note.
    keys.update('initial:' + ch for ch in re.findall(r'(?<!\w)\w', text))
    return keys


def _candidates(batch, topics, terms, requested, cat):
    # Each constraint is checked again against the original text below.
    if batch:
        keys = {'gb:' + min(batch)[:70]}
    elif topics:
        keys = {'topic:' + t for t in topics}
        if 'coverage' in topics:
            # Also find notes indexed before compact MPE was normalized.
            keys.add('word:mpe')
    elif requested:
        names = set(requested[0]['names'])
        keys = {
            'initial:' + alias[0]
            for mapping in (cat.names, cat.codes)
            for alias, rules in mapping.items()
            if alias and any(n in names for n, _, _ in rules)
        }
    else:
        keys = {'word:' + token[:70] for token in terms}
    if not keys:
        return ()
    ids = db.select(BotFactTerm.fact_id).where(BotFactTerm.term.in_(keys))
    return (
        db.session.query(PublicBotFact.id, PublicBotFact.body)
        .filter(PublicBotFact.id.in_(ids))
        .order_by(PublicBotFact.id.desc())
        .yield_per(64)
    )


def lookup(text, cat, context, ai):
    """Return compact state and transient, locally matched public evidence separately."""
    action = ai.get('action')
    text = MPE.sub('m/p/e', text)
    if MPE.search(text) and not re.search(
        r'\b(?:results?|certificates?|coas?|reports?|links?|show|measured)\b', text
    ):
        action = 'fact'
    if action == 'general':
        action = 'fact'
    topics = {key for key, pattern in TOPICS.items() if re.search(pattern, text)}
    policy = re.search(r'\b(?:guarantees?|guaranteed|thresholds?|policy|policies|promised)\b', text)
    guarantee_only = bool(
        GUARANTEE.search(text)
        and not topics
        and not re.search(
            r'\b(?:qualif\w*|eligible|which items|what testing|meet|met|exceed\w*|pass\w*)\b', text
        )
    )
    if guarantee_only:
        action = 'fact'
    # A guarantee or testing policy is never evidence of a measured result.
    if re.search(r'\b(?:measured|readings?|findings|results?|certificates?|coas?|links?)\b', text):
        return None
    if action in {'availability', 'certificates', 'links', 'search', 'compare', 'list', 'latest', 'previous'}:
        return None
    if LAB.search(text) and not topics and not policy:
        return None
    if not topics and not policy and action == 'fact' and ai.get('topic') in TOPICS:
        topics.add(ai['topic'])
    prior = context.get('query', {})
    if prior.get('facts') and not topics and not policy:
        if re.search(r'\b(?:which ones|which items)\b', text):
            topics.add('moq')
        elif BATCH.search(text) and 'what about' in text:
            topics.update(prior.get('topics', []))
    if (
        not topics
        and not policy
        and action != 'fact'
        and not re.search(r'\b(?:who|when|why|where|what|tell|remember|know)\b', text)
    ):
        return None
    if re.search(r'\b(?:inject|dose|dosing|dosage)\b', text):
        return None
    batch = set(BATCH.findall(text))
    inherited_group = ''
    continuing = bool(
        prior.get('facts')
        and (
            ai.get('continuation')
            or re.search(
                r'\b(?:what else|what about|which ones|which items|they|those|that|it|there|them|same)\b', text
            )
        )
    )
    if continuing and batch and prior.get('tags'):
        inherited_group = prior['tags'][0].partition('gb ')[0].strip()
    if not batch and (
        re.search(r'\b(?:those|that|it|there|they|them|which items|which ones|qualified|same)\b', text)
        or continuing
        or (MPE.search(text) and ai.get('continuation'))
    ):
        for tag in context.get('query', {}).get('tags', []):
            batch.update(BATCH.findall(tag))
            inherited_group = tag.partition('gb ')[0].strip()
    terms = tokens(text)

    def group_name(value):
        match = re.search(r'(\w+) gb \d+\b', value)
        if match and match[1] not in {
            'for',
            'on',
            'about',
            'in',
            'from',
            'the',
            'did',
            'was',
            'at',
            'of',
            'during',
            'with',
            'and',
            'had',
            'testing',
            'tests',
            'which',
            'to',
            'reached',
            'moq',
        }:
            return match[1]
        return ''

    group = group_name(text) or inherited_group
    requested = cat.parse(text)['hits']
    if (
        requested
        and not topics
        and not policy
        and (action != 'fact' or not re.search(r'\b(?:about|know|who|where|when|why|history|what is)\b', text))
    ):
        return None
    previous = set(prior.get('facts', [])) if continuing else set()
    cited = set(prior.get('cited', [])) if continuing else set()
    ranked = []
    # A topic is a ranking signal within a batch. Coverage and qualifying
    # products, for example, can be published in separate notes.
    candidates = _candidates(batch, topics, terms, requested, cat)
    if previous and not batch and not requested and not topics and not (terms - {'else', 'more'}):
        candidates = db.session.query(PublicBotFact.id, PublicBotFact.body).filter(
            PublicBotFact.id.in_(previous)
        )
    for row in candidates:
        body = MPE.sub('m/p/e', norm(row.body))
        if guarantee_only and not GUARANTEE.search(body):
            continue
        if group and group_name(body) and group != group_name(body):
            continue
        if batch and not batch.issubset(BATCH.findall(body)):
            continue
        matched = {t for t in topics if re.search(TOPICS[t], body)}
        if (
            topics
            and not matched
            and not (
                batch
                and topics & {'coverage', 'moq'}
                and re.search(TOPICS['moq'] + '|' + TOPICS['coverage'], body)
            )
        ):
            continue
        product_hits = cat.parse(body)['hits']
        if any(
            not any(
                set(a['names']).intersection(b['names'])
                and (not a['strength'] or a['strength'] == b['strength'])
                for b in product_hits
            )
            for a in requested
        ):
            continue
        overlap = terms & tokens(body)
        if group and group_name(body) == group:
            overlap.add('matched group')
        if not (
            (batch and (action == 'fact' or policy))
            or topics
            or row.id in previous
            or (action == 'fact' and requested)
        ) and (not overlap or (action != 'fact' and len(overlap) < min(2, len(terms)))):
            continue
        if 'origin' in topics and not (
            overlap - {'history', 'origins', 'start', 'started', 'founded'} or requested or batch
        ):
            continue
        score = 4 * len(matched) + len(overlap) + int(row.id in previous)
        if MPE.search(text) and MPE.search(body) and not BATCH.search(body):
            score += 8
        if 'what else' in text and row.id in cited:
            score -= 10
        ranked.append((score, row.id, row.body))
        ranked.sort(reverse=True)
        del ranked[6:]
    if not ranked:
        return ({'action': 'fact', 'facts': []}, {}) if topics or policy or action == 'fact' else None
    notes = {key: body for _, key, body in ranked}
    return {
        'action': 'fact',
        'facts': list(notes),
        'tags': [(group + ' gb ' + n).strip() for n in sorted(batch)],
        'topics': sorted(topics),
        **({'focus': 'guarantee'} if guarantee_only else {}),
    }, notes


def notes_for(ids):
    if not ids:
        return {}
    rows = dict(db.session.query(PublicBotFact.id, PublicBotFact.body).filter(PublicBotFact.id.in_(ids)).all())
    return {key: rows[key] for key in ids if key in rows}


def digest(notes):
    return sha256(json.dumps(notes, sort_keys=True).encode()).hexdigest()


def focused_notes(notes, query):
    """Keep qualifications and exceptions while omitting unrelated follow-on sentences."""
    focused = {}
    for key, body in notes.items():
        statements = re.split(r'(?<=[.!?])\s+', body)
        if query.get('focus') == 'guarantee':
            # Keep the guarantee and explicit qualifications. Testing eligibility
            # in another sentence does not establish a condition of sale.
            relevant = [
                s
                for s in statements
                if GUARANTEE.search(s)
                or re.search(
                    r'\b(?:exceptions?|excludes?|excluded|applies|applied|unless|except|however|only)\b|%',
                    s,
                    re.I,
                )
                and not re.search(r'\b(?:testing|tests?|tested|m/p/e)\b', s, re.I)
            ]
            if relevant:
                statements = relevant
        elif query.get('topics') == ['moq']:
            qualified = [
                s
                for s in statements
                if re.search(r'\b(?:reached|met) (?:the )?(?:MOQ|minimum order quantity)[.!?]?$', s, re.I)
                and not re.search(r'\b(?:that|which) (?:reached|met)\b', s, re.I)
            ]
            if qualified:
                statements = qualified
        elif query.get('topics') == ['coverage']:
            coverage = [s for s in statements if re.search(TOPICS['coverage'], MPE.sub('m/p/e', norm(s)))]
            if coverage:
                statements = coverage
        focused[key] = ' '.join(statements) or body
    return focused


def render_notes(rows, query):
    answers = []
    for body in focused_notes(rows, query).values():
        body = re.sub(r'(\d+(?:\.\d+)?%) or greater (purity|fill)\b', r'at least \1 \2', body, flags=re.I)
        body = re.sub(
            r'^(.{1,60}?GB\s*#?\s*\d+) included a vendor guarantee of ',
            r'For \1, the vendor guaranteed ',
            body,
            flags=re.I,
        )
        body = re.sub(
            r'\bfor items that (?:met|reached) MOQ\b',
            'for items that met the minimum order quantity',
            body,
            flags=re.I,
        )
        body = re.sub(
            r'\bM\s*/?\s*P\s*/?\s*E\b(?: testing)?', 'mass, purity and endotoxin testing', body, flags=re.I
        )
        body = re.sub(r'\b(?:the )?MOQ\b', 'the minimum order quantity', body, flags=re.I)
        if body not in answers:
            answers.append(body)
    return '\n\n'.join(answers) or 'I don’t have enough information to answer that yet.'
