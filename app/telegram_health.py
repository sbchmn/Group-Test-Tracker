"""Bounded aggregate Telegram health data; no identities or message content."""

from datetime import datetime
from time import time

from flask import current_app
from sqlalchemy import func, select
from sqlalchemy.exc import SQLAlchemyError

from . import db
from .models import TelegramDelivery, TelegramInbox, TelegramRateSlot
from .saas import subscription_access_allowed, subscription_is_readonly
from .telegram_client import TelegramFailure
from .telegram_limits import _at, _identity, _set, _stored
from .telegram_ownership import ownership_scope
from .telegram_queue import _ACTIVE, _RETENTION


_METRICS = {
    'webhook', 'duplicate', 'callback', 'delivered', 'deferred', 'flood_control', 'uncertain',
    'credentials_invalid', 'permission_denied', 'permanent_failure', 'webhook_owner_unverified', 'inbox_overflow',
}
_LOG_EVENTS = {'webhook_owner_unverified', 'inbox_overflow', 'uncertain', 'credentials_invalid', 'permission_denied'}
STALE_SECONDS = 120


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
        if category == 'webhook':
            _set(conn, bot_id, 'last:intake', timestamp)
        if category in _LOG_EVENTS:
            scope = f'warned:{category}'
            if timestamp - _at(conn, bot_id, scope) >= 60:
                _set(conn, bot_id, scope, timestamp)
                return True

    if _write(token, store) or (not token and category == 'inbox_overflow'):
        current_app.logger.warning('Telegram operational failure: category=%s', category)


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
        return _stored(lambda conn: operation(conn, bot), bot)
    except TelegramFailure as exc:
        current_app.logger.warning('Telegram health data could not be recorded: %s', exc.code)


def _queue_stats(model, filter_by, timestamp, *, offset=0):
    count, oldest = db.session.execute(select(func.count(), func.min(timestamp)).where(
        model.state.in_(_ACTIVE), (model.state == 'processing') | (model.expires_at > datetime.utcnow()), filter_by,
    )).one()
    return {'depth': count, 'oldest_seconds': max(0, int(offset + (datetime.utcnow() - oldest).total_seconds())) if oldest else None}


def dashboard(token, configured_owner=None):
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
    where_inbox = TelegramInbox.bot_id.in_((bot, ''))

    def recent(model, scope, outcome):
        return db.session.scalar(select(func.count()).where(
            scope, model.state == outcome, model.finished_at >= datetime.utcnow() - _RETENTION,
        ))

    heartbeats = {name.removeprefix('heartbeat:'): max(0, int(now - stamp))
                  for name, stamp in state.items() if name.startswith('heartbeat:')}
    try:
        inbox = _queue_stats(TelegramInbox, where_inbox, TelegramInbox.expires_at, offset=86400)
        outbound = _queue_stats(TelegramDelivery, where_outbound, TelegramDelivery.created_at)
        uncertain_inbox = recent(TelegramInbox, where_inbox, 'uncertain')
        uncertain_outbound = recent(TelegramDelivery, where_outbound, 'uncertain')
        expired_responses = recent(TelegramDelivery, (TelegramDelivery.provider == 'response') & where_outbound, 'expired')
    except SQLAlchemyError as exc:
        db.session.rollback()
        current_app.logger.warning('Telegram queue health unavailable: type=%s', type(exc).__name__)
        return {'configured': True, 'unavailable': True}
    last_intake = state.get('last:intake')
    processor_available = heartbeats.get('poll_inbox', STALE_SECONDS + 1) <= STALE_SECONDS
    observed_owner = state.get(f'observed:{ownership_scope(configured_owner, credential)}', 0) if configured_owner else 0
    ownership = ('registration_required' if not configured_owner else 'last_verified' if observed_owner > 0 else
                 'mismatch' if observed_owner < 0 else 'unverified')
    processing_enabled = subscription_access_allowed() and not subscription_is_readonly()
    return {
        'configured': True, 'invalid': bool(state.get(f'credential:{credential}')),
        'blocked': blocked, 'permission_blocks': permissions,
        'pause_seconds': max(0, int(state.get('pause', 0) - now + 0.999)),
        'heartbeats': heartbeats, 'ownership': ownership, 'processor_available': processor_available,
        'processing_enabled': processing_enabled,
        'ownership_age': max(0, int(now - abs(observed_owner))) if observed_owner else None,
        'last_intake_age': max(0, int(now - last_intake)) if last_intake else None,
        'intake_without_processor': processing_enabled and not processor_available and bool(inbox['depth'] or (
            last_intake and now - last_intake <= STALE_SECONDS
        )),
        'counts': counts,
        'mean_ms': {kind: round(total / counts[kind], 1) if counts[kind] else None for kind, total in totals.items()},
        'inbox': inbox,
        'outbound': outbound,
        'uncertain_inbox': uncertain_inbox,
        'uncertain_outbound': uncertain_outbound,
        'expired_responses': expired_responses,
    }
