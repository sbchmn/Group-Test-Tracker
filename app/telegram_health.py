"""Bounded aggregate Telegram health data; no identities or message content."""

from datetime import datetime
from time import time

from flask import current_app
from sqlalchemy import func, select

from . import db
from .models import TelegramDelivery, TelegramInbox, TelegramRateSlot
from .telegram_client import TelegramFailure
from .telegram_limits import _at, _identity, _set, _stored
from .telegram_queue import _ACTIVE, _RETENTION


_METRICS = {
    'webhook', 'duplicate', 'callback', 'delivered', 'deferred', 'flood_control', 'uncertain',
    'credentials_invalid', 'permission_denied', 'permanent_failure',
}


def _hour(timestamp):
    return f'{int(timestamp // 3600):010d}'


def measure(token, category, *, elapsed=None):
    if category not in _METRICS:
        raise ValueError('Unknown Telegram health metric.')
    timestamp = time()

    def store(conn, bot_id):
        prefix = f'metric:{_hour(timestamp)}:{category}'
        _set(conn, bot_id, prefix, _at(conn, bot_id, prefix) + 1)
        if elapsed is not None:
            scope = prefix + ':ms'
            _set(conn, bot_id, scope, _at(conn, bot_id, scope) + max(0, elapsed * 1000))

    _write(token, store)


def heartbeat(token, queue):
    timestamp = time()

    def store(conn, bot_id):
        _set(conn, bot_id, f'heartbeat:{queue}', timestamp)
        if queue == 'poll_inbox':
            table = TelegramRateSlot.__table__
            conn.execute(table.delete().where(
                table.c.bot_id == bot_id, table.c.scope.like('metric:%'),
                table.c.scope < f'metric:{_hour(timestamp - _RETENTION.total_seconds())}',
            ))

    _write(token, store)


def _write(token, operation):
    if not token:
        return
    try:
        bot, _ = _identity(token)
        _stored(lambda conn: operation(conn, bot), bot)
    except TelegramFailure as exc:
        current_app.logger.warning('Telegram health data could not be recorded: %s', exc.code)


def _queue_stats(model, filter_by, timestamp, *, offset=0):
    count, oldest = db.session.execute(select(func.count(), func.min(timestamp)).where(
        model.state.in_(_ACTIVE), (model.state == 'processing') | (model.expires_at > datetime.utcnow()), filter_by,
    )).one()
    return {'depth': count, 'oldest_seconds': max(0, int(offset + (datetime.utcnow() - oldest).total_seconds())) if oldest else None}


def dashboard(token):
    if not token:
        return {'configured': False}
    try:
        bot, credential = _identity(token)
    except TelegramFailure:
        return {'configured': True, 'invalid': True}
    now = time()

    def collect(conn):
        table = TelegramRateSlot.__table__
        rows = list(conn.execute(select(table.c.scope, table.c.available_at).where(table.c.bot_id == bot)))
        return ({scope: value for scope, value in rows if not scope.startswith(('private:', 'chat:', 'perm:'))},
                sum(scope.startswith(('private:', 'chat:')) and value != 0 for scope, value in rows),
                sum(scope.startswith('perm:') and value < 0 for scope, value in rows))

    try:
        state, blocked, permissions = _stored(collect, bot)
    except TelegramFailure:
        return {'configured': True, 'unavailable': True}
    cutoff = _hour(now - _RETENTION.total_seconds())
    counts = {code: 0 for code in _METRICS}
    totals = {'webhook': 0, 'callback': 0}
    for key, value in state.items():
        if not key.startswith('metric:'):
            continue
        _, bucket, category, *unit = key.split(':')
        if bucket >= cutoff:
            if unit and category in totals:
                totals[category] += value
            elif category in counts:
                counts[category] += int(value)
    where_outbound = ((TelegramDelivery.provider == 'telegram') |
                      ((TelegramDelivery.provider == 'response') & TelegramDelivery.destination.startswith(bot + ':')))
    where_inbox = TelegramInbox.bot_id == bot
    def uncertain(model, scope):
        return db.session.scalar(select(func.count()).where(
            scope, model.state == 'uncertain', model.finished_at >= datetime.utcnow() - _RETENTION,
        ))

    return {
        'configured': True, 'invalid': bool(state.get(f'credential:{credential}')),
        'blocked': blocked, 'permission_blocks': permissions,
        'pause_seconds': max(0, int(state.get('pause', 0) - now + 0.999)),
        'heartbeats': {name.removeprefix('heartbeat:'): max(0, int(now - stamp))
                       for name, stamp in state.items() if name.startswith('heartbeat:')},
        'counts': counts,
        'mean_ms': {kind: round(total / counts[kind], 1) if counts[kind] else None for kind, total in totals.items()},
        'inbox': _queue_stats(TelegramInbox, where_inbox, TelegramInbox.expires_at, offset=86400),
        'outbound': _queue_stats(TelegramDelivery, where_outbound, TelegramDelivery.created_at),
        'uncertain_inbox': uncertain(TelegramInbox, where_inbox),
        'uncertain_outbound': uncertain(TelegramDelivery, where_outbound),
    }
