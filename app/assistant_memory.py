"""Reuse expiring delivery state. Never save chat transcripts, notes or measurement text."""

import hashlib
import json
import os
from datetime import UTC, datetime, timedelta
from functools import lru_cache
from types import SimpleNamespace

from flask import current_app
from redis import Redis, RedisError
from redis.backoff import NoBackoff
from redis.retry import Retry

from .assistant_runtime import MAX_EXCHANGES
from .models import ResultChatState


@lru_cache(maxsize=2)
def _client(url):
    return Redis.from_url(
        url, socket_timeout=0.2, socket_connect_timeout=0.2, retry=Retry(NoBackoff(), 0), decode_responses=True
    )


def redis_url():
    return current_app.config.get('ASSISTANT_REDIS_URL') or os.environ.get('ASSISTANT_REDIS_URL')


def _cache(scope):
    url = redis_url()
    if not url:
        return None, None
    prefix = current_app.config.get('ASSISTANT_CACHE_NAMESPACE') or os.getenv(
        'ASSISTANT_CACHE_NAMESPACE', 'gtm'
    )
    return _client(url), prefix + ':assistant:' + hashlib.sha256(scope.encode()).hexdigest()


def compact(context):
    query = context.get('query', {})
    # Keep the goal and core filters even if a long menu would overflow the summary.
    subject = {}
    for key in (
        'pending', 'name', 'strength', 'tags', 'collection', 'goal', 'interpret_results', 'discovery',
        'form', 'report', 'finding', 'topics', 'focus', 'vendor', 'date', 'strength_options', 'exclusions',
    ):
        if query.get(key) and len(json.dumps({**subject, key: query[key]}, ensure_ascii=False)) <= 320:
            subject[key] = query[key]
    return {
        'subject': subject,
        'action': query.get('action'),
        'matches': len(context.get('ids', [])),
        '_ids': context.get('ids', [])[:8],
        'notes': len(query.get('facts', [])),
    }


def public_history(history):
    """Exclude internal IDs even when passing an older topic to the composer."""
    return [{k: v for k, v in item.items() if k != '_ids'} for item in history]


def summary(history):
    """One compact reference per distinct subject, retaining the newest corrections."""
    subjects = []
    seen = set()
    for index, row in enumerate(history, 1):
        item = row['subject']
        label = (item.get('name') or item.get('collection') or item.get('discovery')
                 or item.get('goal') or item.get('focus') or ' '.join(item.get('topics', [])))
        key = (label, item.get('strength'), item.get('collection'), tuple(item.get('tags', [])))
        if not label or key in seen:
            continue
        seen.add(key)
        subjects.append({'history_index': index, 'subject': label[:100],
                         **{k: item[k] for k in ('strength', 'tags', 'collection', 'pending', 'goal') if k in item}})
    return subjects


def created(state):
    # Rows written before the migration always lived for 15 minutes.
    return state.created_at or state.expires_at - timedelta(minutes=15)


def snapshot(state):
    return SimpleNamespace(key=state.key, created_at=created(state), expires_at=state.expires_at, context=state.context)


def cache_exchange(scope, state):
    try:
        client, key = _cache(scope)
        if client is not None:
            record = [
                state.key,
                state.expires_at.isoformat(),
                bool(state.context.get('private')),
                compact(state.context),
                created(state).isoformat(),
            ]
            ttl = int((state.expires_at - created(state)).total_seconds())
            with client.pipeline() as pipe:
                pipe.lpush(key, json.dumps(record)).ltrim(key, 0, MAX_EXCHANGES - 1).expire(key, ttl).execute()
    except (ValueError, RedisError):
        current_app.logger.warning('Assistant memory cache write failed. Using SQL.')


def history(scope, state, maximum, cutoff, prefetched=None):
    if not state or not maximum:
        return []
    now = datetime.utcnow()
    try:
        client, key = _cache(scope)
        if client is not None:
            records = [json.loads(raw) for raw in client.lrange(key, 0, maximum - 1)]
            if records and records[0][0] == state.key and records[0][1] == state.expires_at.isoformat():
                return [
                    item
                    for _, when, private, item, sent in records
                    if cutoff < datetime.fromisoformat(sent) <= created(state)
                    and datetime.fromisoformat(when) > now and private == bool(state.context.get('private'))
                ]
    except (ValueError, RedisError, TypeError, IndexError, KeyError):
        current_app.logger.warning('Assistant memory cache read failed. Using SQL.')
    rows = prefetched
    if rows is None:
        rows = (
            ResultChatState.query.filter(
                ResultChatState.key.startswith(f'reply:{scope}:', autoescape=True),
                ResultChatState.expires_at > now,
                ResultChatState.created_at > cutoff,
                ResultChatState.created_at < created(state),
            )
            .order_by(ResultChatState.created_at.desc())
            .limit(maximum - 1)
            .all()
            if maximum > 1
            else []
        )
    return [
        compact(row.context)
        for row in [state, *rows][:maximum]
        if row.expires_at > now and created(row) > cutoff
        and row.context
        and bool(row.context.get('private')) == bool(state.context.get('private'))
    ]


def cutoff(minutes):
    return datetime.now(UTC).replace(tzinfo=None) - timedelta(minutes=minutes)
