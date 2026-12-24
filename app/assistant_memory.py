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
    subject = {
        k: query[k]
        for k in (
            'name',
            'discovery',
            'strength',
            'strength_options',
            'form',
            'tags',
            'exclusions',
            'topics',
            'report',
            'finding',
            'pending',
            'goal',
        )
        if query.get(k)
    }
    if len(json.dumps(subject)) > 320:
        subject = {}
    return {
        'subject': subject,
        'action': query.get('action'),
        'matches': len(context.get('ids', [])),
        '_ids': context.get('ids', [])[:8],
        'notes': len(query.get('facts', [])),
    }


def snapshot(state):
    return SimpleNamespace(key=state.key, expires_at=state.expires_at, context=state.context)


def cache_exchange(scope, state):
    try:
        client, key = _cache(scope)
        if client is not None:
            record = [
                state.key,
                state.expires_at.isoformat(),
                bool(state.context.get('private')),
                compact(state.context),
            ]
            with client.pipeline() as pipe:
                pipe.lpush(key, json.dumps(record)).ltrim(key, 0, 3).expire(key, 900).execute()
    except (ValueError, RedisError):
        current_app.logger.warning('Assistant memory cache write failed. Using SQL.')


def history(scope, state, maximum, cutoff, prefetched=None):
    if not state or not maximum:
        return []
    try:
        client, key = _cache(scope)
        if client is not None:
            records = [json.loads(raw) for raw in client.lrange(key, 0, maximum - 1)]
            if records and records[0][0] == state.key and records[0][1] == state.expires_at.isoformat():
                return [
                    item
                    for _, when, private, item in records
                    if datetime.fromisoformat(when) > cutoff and private == bool(state.context.get('private'))
                ]
    except (ValueError, RedisError, TypeError, IndexError, KeyError):
        current_app.logger.warning('Assistant memory cache read failed. Using SQL.')
    rows = prefetched
    if rows is None:
        rows = (
            ResultChatState.query.filter(
                ResultChatState.key.startswith(f'reply:{scope}:', autoescape=True),
                ResultChatState.expires_at > cutoff,
                ResultChatState.expires_at < state.expires_at,
            )
            .order_by(ResultChatState.expires_at.desc())
            .limit(maximum - 1)
            .all()
            if maximum > 1
            else []
        )
    return [
        compact(row.context)
        for row in [state, *rows][:maximum]
        if row.expires_at > cutoff
        and row.context
        and bool(row.context.get('private')) == bool(state.context.get('private'))
    ]


def cutoff(minutes):
    # Expiry is also the indexed creation timestamp + the delivery button lifetime.
    return datetime.now(UTC).replace(tzinfo=None) + timedelta(minutes=15 - minutes)
