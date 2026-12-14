"""Database-backed Discord coordination and bounded operational metrics."""

import json
import time
from hashlib import sha256

from sqlalchemy import delete

from . import db
from .models import NotificationConfig, TelegramRateSlot
from .telegram_queue import queue_guard


def fingerprint(value):
    return sha256(value.encode()).hexdigest()[:32]


def read_setting(key, default=None):
    row = NotificationConfig.query.filter_by(key=key).first()
    return row.value if row else default


def set_setting(key, value):
    row = NotificationConfig.query.filter_by(key=key).first() or NotificationConfig(key=key)
    row.value = value
    db.session.add(row)


def read_state(key):
    return json.loads(read_setting(key, '{}') or '{}')


def write_state(key, state):
    set_setting(key, json.dumps(state, separators=(',', ':')))


def slot(scope, value=None):
    scope = f'discord:{scope}'
    row = db.session.get(TelegramRateSlot, ('', scope))
    if value is not None:
        if row is None:
            row = TelegramRateSlot(bot_id='', scope=scope)
            db.session.add(row)
        row.available_at = value
    return row.available_at if row else 0


def pause_until(identity):
    return slot(f'pause:{identity}')


_BLOCK_CODES = {
    'private_delivery_unavailable': 1, 'user_unavailable': 2, 'channel_unavailable': 3,
    'missing_access': 4, 'permission_denied': 5,
}


def destination_key(identity, destination, kind):
    return f'block:{fingerprint(f"{identity}:{kind}:{destination}")}'


def destination_block(identity, destination, kind):
    value = slot(destination_key(identity, destination, kind))
    return next((code for code, number in _BLOCK_CODES.items() if value == number), None)


def record_destination_block(identity, destination, kind, category):
    if category in _BLOCK_CODES:
        slot(destination_key(identity, destination, kind), _BLOCK_CODES[category])


def clear_destination_block(identity, destination, kind):
    queue_guard('discord-state')
    key = destination_key(identity, str(destination), kind)
    if slot(key):
        slot(key, 0)
    db.session.commit()


def reserve_interaction(user_id, channel_id, guild_id):
    queue_guard('discord-interaction-admission')
    minute = int(time.time() // 60)
    buckets = [('global', 180), (f'user:{user_id}', 20), (f'channel:{channel_id}', 90)]
    if guild_id is not None:
        buckets.append((f'guild:{guild_id}', 120))
    for key, limit in buckets:
        scope = f'admit:{fingerprint(key)}'
        window, count = divmod(int(slot(scope)), 1024)
        if window == minute and count >= limit:
            return False
        slot(scope, minute * 1024 + (count if window == minute else 0) + 1)
    return True


def gateway_health(identity, status, *, latency=None):
    queue_guard('discord-health')
    state = read_state('discord_gateway_health')
    if state.get('identity') != identity:
        state = {'identity': identity}
    if status == 'connected' and state.get('status') != 'connected':
        if state.get('last_connected'):
            state['reconnects'] = state.get('reconnects', 0) + 1
        state['last_connected'] = int(time.time())
    state.update(status=status, updated_at=int(time.time()), heartbeat_ms=latency)
    write_state('discord_gateway_health', state)
    db.session.commit()


def metric_totals(samples):
    if not samples:
        return
    queue_guard('discord-health')
    periods = read_state('discord_metric_totals')
    hour = int(time.time() // 3600)
    periods = {key: value for key, value in periods.items() if hour - int(key) < 24}
    bucket = periods.setdefault(str(hour), {})
    for key, value in samples.items():
        bucket[key] = bucket.get(key, 0) + value
    write_state('discord_metric_totals', periods)
    db.session.execute(delete(TelegramRateSlot).where(
        TelegramRateSlot.bot_id == '', TelegramRateSlot.scope.like('discord:admit:%'),
        TelegramRateSlot.available_at < (int(time.time() // 60) - 120) * 1024,
    ))
    db.session.commit()
