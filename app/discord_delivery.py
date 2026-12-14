"""Durable Discord sends consumed by the authenticated discord.py gateway."""

import asyncio
import json
import math
import random
import re
import time
from datetime import datetime, timedelta, timezone
from typing import NamedTuple
from urllib.parse import urlsplit
from uuid import uuid4

import discord
from aiohttp import ClientError
from cryptography.fernet import InvalidToken
from flask import current_app
from sqlalchemy import case, func, select, update
from sqlalchemy.orm import aliased

from . import db
from .discord_state import destination_block, fingerprint as token_fingerprint, metric_totals, pause_until, read_state, record_destination_block, set_setting, slot
from .models import GroupTest, Participation, TelegramDelivery, TelegramRateSlot, User
from .saas import subscription_access_allowed
from .telegram_queue import _ACTIVE, _cipher, begin, claim, finish, queue_guard, reap


_GATEWAY_SCOPE = 'queue:discord-gateway'
_PROVIDERS = ('discord', 'discord_dm', 'disc_hook')
_MAX_ATTEMPTS = 6
_QUEUE_LIMIT = 2000
INVALID_TOKEN_KEY = 'discord_invalid_token_fingerprint'


def gateway_lease(previous=None, *, release=False):
    queue_guard('discord-gateway-lock')
    slot = db.session.get(TelegramRateSlot, ('', _GATEWAY_SCOPE))
    if slot is None:
        slot = TelegramRateSlot(bot_id='', scope=_GATEWAY_SCOPE, available_at=0)
        db.session.add(slot)
    now = time.time()
    if previous is None:
        owns_slot = slot.available_at <= now
    else:
        owns_slot = slot.available_at == previous and (release or previous > now)
    if not owns_slot:
        db.session.rollback()
        return None
    slot.available_at = 0 if release else now + 30
    expiry = slot.available_at
    db.session.commit()
    return expiry


class DiscordOutcome(NamedTuple):
    category: str
    retry_after: float | None = None
    message_id: str | None = None


def valid_snowflake(value):
    return bool(value and len(value) <= 20 and value.isascii() and value.isdecimal() and 1 <= int(value) < 2**64)


def webhook_config(value):
    url = str(value or '').strip()
    try:
        parsed = urlsplit(url)
    except ValueError:
        return ''
    if (parsed.scheme == 'https' and parsed.netloc.lower() in {'discord.com', 'discordapp.com', 'canary.discord.com', 'ptb.discord.com'}
            and not parsed.query and not parsed.fragment):
        parts = parsed.path.strip('/').split('/')
        if parts and parts[0] == 'api' and len(parts) == 5 and parts[1] in {'v9', 'v10'}:
            parts.pop(1)
        if (len(parts) == 4 and parts[:2] == ['api', 'webhooks'] and len(parts[2]) >= 17
                and valid_snowflake(parts[2]) and re.fullmatch(r'[A-Za-z0-9._-]{60,250}', parts[3])):
            return f'https://discord.com/api/webhooks/{parts[2]}/{parts[3]}'
    return ''


def webhook_destination(url):
    return urlsplit(url).path.strip('/').split('/')[-2]


def discord_queue_room(parts):
    queue_guard('discord')
    active = db.session.scalars(select(TelegramDelivery.id).where(
        TelegramDelivery.provider.in_(_PROVIDERS), TelegramDelivery.state.in_(_ACTIVE),
    ).limit(_QUEUE_LIMIT).with_for_update()).all()
    return len(active) + parts <= _QUEUE_LIMIT


def outbound_suspended():
    from .notifications import _get_config

    return str(_get_config('discord_outbound_suspended') or '').lower() == 'true'


def retry_after(error):
    value = error.retry_after if isinstance(error, discord.RateLimited) else error.response.headers.get('Retry-After', '60')
    try:
        delay = float(value)
    except (TypeError, ValueError):
        delay = 60
    return delay if math.isfinite(delay) and delay > 0 else 60


def delivery_dashboard(token, webhook=''):
    from .notifications import _get_config

    token = str(token or '').strip()
    if not subscription_access_allowed('discord_bot'):
        return {'status': 'entitlement disabled'}
    identity = token_fingerprint(token or webhook) if token or webhook else ''
    lease = db.session.get(TelegramRateSlot, ('', _GATEWAY_SCOPE))
    delivery = TelegramDelivery
    hook_identity = token_fingerprint(webhook) if webhook else ''
    target = delivery.provider.in_(_PROVIDERS) & (
        delivery.destination.startswith(identity + ':') | delivery.destination.startswith(hook_identity + ':')
    )
    now = datetime.utcnow()
    depth, oldest = db.session.execute(select(func.count(), func.min(delivery.created_at)).where(
        target, delivery.state.in_(_ACTIVE), delivery.expires_at > now,
    )).one()
    states = dict(db.session.execute(select(delivery.state, func.count()).where(
        target, delivery.finished_at >= now - timedelta(hours=24),
    ).group_by(delivery.state)).all())
    leased = bool(lease and lease.available_at > time.time())
    health = read_state('discord_gateway_health')
    health = health if health.get('identity') == identity else {}
    invalid = bool(identity and _get_config(INVALID_TOKEN_KEY) == identity)
    status = ('unconfigured' if not identity else 'suspended' if outbound_suspended() else
              'credentials invalid' if invalid else health.get('status', 'starting') if leased else 'worker offline')
    metrics = {}
    hour = int(time.time() // 3600)
    for key, bucket in read_state('discord_metric_totals').items():
        if hour - int(key) < 24:
            for name, value in bucket.items():
                metrics[name] = metrics.get(name, 0) + value
    return {
        'status': status,
        'last_connected': datetime.fromtimestamp(health['last_connected'], timezone.utc).strftime('%Y-%m-%d %H:%M:%S UTC')
        if health.get('last_connected') else None,
        'heartbeat_ms': health.get('heartbeat_ms'),
        'reconnects': health.get('reconnects', 0), 'pause_seconds': max(0, math.ceil(pause_until(identity) - time.time())),
        'metrics': metrics,
        'depth': depth,
        'oldest_seconds': max(0, int((now - oldest).total_seconds())) if oldest else None,
        'states': states,
    }


def enqueue_discord(token, destination, payloads, *, user_id=None, webhook=False, event_key=None, group_test_id=None):
    if not token or not payloads or not subscription_access_allowed('discord_bot') or outbound_suspended():
        return False
    if not valid_snowflake(destination):
        current_app.logger.warning('Discord delivery not queued: invalid destination')
        return False
    identity = token_fingerprint(token)
    provider = 'discord_dm' if user_id is not None else 'disc_hook' if webhook else 'discord'
    has_room = discord_queue_room(len(payloads))
    if event_key and TelegramDelivery.query.filter_by(provider=provider, event_key=event_key).with_for_update().first():
        db.session.commit()
        return True
    if not has_room:
        current_app.logger.error('Discord delivery queue is full')
        db.session.rollback()
        return False
    now = datetime.utcnow()
    key = event_key or f'discord:{uuid4().hex}'
    private = user_id is not None
    for index, payload in enumerate(payloads):
        stored = payload
        if private:
            data = json.dumps({
                'destination': destination, 'user_id': user_id, 'payload': payload,
                'group_test_id': group_test_id,
            }).encode()
            stored = {'encrypted': _cipher(current_app.secret_key).encrypt(data).decode()}
        db.session.add(TelegramDelivery(
            provider=provider, event_key=key, part=index, payload=stored,
            destination=f'{identity}:{"private" if private else destination}',
            available_at=now, expires_at=now + timedelta(hours=24),
        ))
    db.session.commit()
    return True


def next_delivery(token, *, webhook='', lease=None):
    from .notifications import _get_config

    configured_token = str(_get_config('discord_bot_token') or '').strip()
    if configured_token and _get_config(INVALID_TOKEN_KEY) == token_fingerprint(configured_token):
        configured_token = ''
    if (not subscription_access_allowed('discord_bot') or outbound_suspended()
            or token != configured_token
            or (webhook and webhook != webhook_config(_get_config('discord_webhook_url')))):
        return None
    if lease is not None:
        owner = db.session.get(TelegramRateSlot, ('', _GATEWAY_SCOPE))
        if not owner or owner.available_at != lease or lease <= time.time():
            return None
    identity = token_fingerprint(token) if token else ''
    hook_identity = token_fingerprint(webhook) if webhook else ''
    identities = [key for key in (identity, hook_identity) if key and pause_until(key) <= time.time()
                  and _get_config(INVALID_TOKEN_KEY) != key]
    if not identities:
        return None
    delivery = TelegramDelivery
    earlier = aliased(delivery)
    blocked = select(earlier.id).where(
        earlier.event_key == delivery.event_key, earlier.provider == delivery.provider,
        earlier.part < delivery.part, earlier.state.in_(_ACTIVE),
    ).exists()
    now = datetime.utcnow()
    ready = select(delivery.id).where(
        delivery.provider.in_(('discord', 'discord_dm', 'disc_hook') if token else ('disc_hook',)),
        delivery.state.in_(('pending', 'preparing')),
        delivery.available_at <= now, delivery.expires_at > now, ~blocked,
    )
    for key in (identity, hook_identity):
        if key and key not in identities:
            ready = ready.where(~delivery.destination.startswith(key + ':'))
    row = claim(delivery, ready.order_by(
        case((delivery.provider == 'discord_dm', 0), else_=1), delivery.id,
    ), now)
    if row is None:
        return None
    fingerprint, _, destination = row.destination.partition(':')
    hook = row.provider == 'disc_hook'
    if fingerprint != (hook_identity if hook else identity):
        finish(delivery, row.id, row.attempts, 'suppressed', error='credentials_changed')
        return None
    if row.event_key.startswith('new-test:') and db.session.get(GroupTest, int(row.event_key.partition(':')[2])) is None:
        finish(delivery, row.id, row.attempts, 'suppressed', error='event_no_longer_relevant')
        return None
    private = row.provider == 'discord_dm'
    payload = row.payload
    if private:
        for secret in (current_app.secret_key, *reversed(current_app.config.get('SECRET_KEY_FALLBACKS') or ())):
            try:
                details = json.loads(_cipher(secret).decrypt(payload['encrypted'].encode()))
                break
            except InvalidToken:
                continue
        else:
            finish(delivery, row.id, row.attempts, 'failed', error='stored_response_unreadable')
            return None
        user = db.session.get(User, details['user_id'])
        destination = details['destination']
        if (not user or not user.is_active or user.notification_channel != 'discord'
                or user.discord_user_id != destination):
            finish(delivery, row.id, row.attempts, 'suppressed', error='recipient_not_authorized')
            return None
        if (group_test_id := details.get('group_test_id')) is not None:
            test = db.session.get(GroupTest, group_test_id)
            participant = Participation.query.filter_by(
                group_test_id=group_test_id, user_id=user.id, approved=True, denied=False,
            ).first()
            if not (user.receive_group_test_notifications and test and participant and test.can_user_see(user)):
                finish(delivery, row.id, row.attempts, 'suppressed', error='event_no_longer_relevant')
                return None
        payload = details['payload']
    elif not hook and destination != str(_get_config('discord_status_channel_id') or '').strip():
        finish(delivery, row.id, row.attempts, 'suppressed', error='destination_changed')
        return None
    kind = 'dm' if private else 'webhook' if hook else 'channel'
    if (category := destination_block(fingerprint, destination, kind)):
        finish(delivery, row.id, row.attempts, 'suppressed', error=category)
        return None
    if begin(delivery, row.id, row.attempts, datetime.utcnow()):
        return row.id, row.attempts, destination, private, {**payload, '_webhook': True} if hook else payload
    return None


async def send_delivery(bot, row_id, destination, private, payload, *, webhook=None):
    """Return sanitized outcomes; never requeue ambiguous message creation."""
    sending = False
    try:
        if not valid_snowflake(destination):
            return DiscordOutcome('user_unavailable' if private else 'channel_unavailable')
        mentions = discord.AllowedMentions.none()
        if payload.get('_webhook'):
            if not webhook:
                return DiscordOutcome('channel_unavailable')
            sending = True
            message = await webhook.send(payload['content'], username=payload['username'], allowed_mentions=mentions, wait=True)
            return DiscordOutcome('delivered', message_id=str(message.id))
        target = discord.Object(id=int(destination))
        channel = await bot.create_dm(target) if private else bot.get_partial_messageable(target.id)
        view = None
        if payload.get('components'):
            view = discord.ui.View(timeout=None)
            for index, row in enumerate(payload['components']):
                for button in row['components']:
                    view.add_item(discord.ui.Button(label=button['label'], url=button['url'], row=index))
        sending = True
        message = await channel.send(
            payload['content'], view=view, allowed_mentions=mentions, nonce=f'gtt-{row_id}',
        )
        return DiscordOutcome('delivered', message_id=str(message.id))
    except discord.RateLimited as exc:
        return DiscordOutcome('flood_control', retry_after(exc))
    except discord.HTTPException as exc:
        if exc.status == 401:
            category = 'channel_unavailable' if payload.get('_webhook') else 'credentials_invalid'
        elif exc.code == 50007 and private:
            category = 'private_delivery_unavailable'
        elif exc.code == 10013:
            category = 'user_unavailable'
        elif exc.code in {10003, 10015}:
            category = 'channel_unavailable'
        elif exc.code == 50001:
            category = 'missing_access'
        elif exc.code == 50013:
            category = 'permission_denied'
        elif exc.status == 429:
            return DiscordOutcome('flood_control', retry_after(exc))
        elif exc.status >= 500:
            category = 'uncertain' if sending else 'busy'
        else:
            category = 'malformed_request' if exc.status == 400 else 'provider_rejected'
        return DiscordOutcome(category)
    except (TimeoutError, ClientError, OSError):
        return DiscordOutcome('uncertain' if sending else 'busy')


def complete_delivery(row_id, attempt, outcome, destination=None):
    category, delay, message_id = outcome
    row = db.session.get(TelegramDelivery, row_id)
    if row is None or row.attempts != attempt or row.state != 'processing':
        current_app.logger.warning('Discord delivery completion lost ownership: job=%s', row_id)
        return
    identity, _, stored_destination = row.destination.partition(':')
    now = datetime.utcnow()
    wait = max(delay or 0, min(60, 2 ** min(attempt, 6))) + random.uniform(0, 0.5)
    if category in {'flood_control', 'credentials_invalid', 'private_delivery_unavailable', 'user_unavailable',
                    'channel_unavailable', 'missing_access', 'permission_denied'}:
        queue_guard('discord-state')
    if category == 'flood_control':
        slot(f'pause:{identity}', max(pause_until(identity), time.time() + wait))
    if category == 'credentials_invalid' and row.provider != 'disc_hook':
        set_setting(INVALID_TOKEN_KEY, identity)
    kind = 'dm' if row.provider == 'discord_dm' else 'webhook' if row.provider == 'disc_hook' else 'channel'
    if destination:
        record_destination_block(identity, destination, kind, category)
    elif kind != 'dm':
        record_destination_block(identity, stored_destination, kind, category)
    if category in {'flood_control', 'busy'}:
        if attempt < _MAX_ATTEMPTS:
            remaining = max(0, (row.expires_at - now).total_seconds())
            finish(TelegramDelivery, row_id, attempt, 'pending', error=category,
                   available_at=now + timedelta(seconds=min(wait, remaining)))
            return
        category = f'{category}_exhausted'
    if category == 'delivered':
        finish(TelegramDelivery, row_id, attempt, 'delivered', message_id=message_id)
    else:
        if finish(TelegramDelivery, row_id, attempt, 'uncertain' if category == 'uncertain' else 'failed',
                          error=category, commit=False):
            db.session.execute(update(TelegramDelivery).where(
                TelegramDelivery.event_key == row.event_key, TelegramDelivery.provider == row.provider,
                TelegramDelivery.part > row.part, TelegramDelivery.state == 'pending',
            ).values(state='suppressed', error='earlier_part_failed', finished_at=datetime.utcnow(), payload=None))
        db.session.commit()
        current_app.logger.warning('Discord delivery ended: job=%s category=%s', row_id, category)


async def poll_discord_delivery(bot, token, run_db, *, webhook_url='', webhook=None, lease=lambda: None, stopped=None):
    next_reap = 0
    while (stopped is None or not stopped.is_set()) and (bot is None or not bot.is_closed()):
        if time.monotonic() >= next_reap:
            await run_db(reap, TelegramDelivery, datetime.utcnow(), providers=_PROVIDERS)
            next_reap = time.monotonic() + 60
        item = await run_db(next_delivery, token, webhook=webhook_url, lease=lease())
        if item is None:
            await asyncio.sleep(0.5)
            continue
        row_id, attempt, destination, private, payload = item
        expiry = lease()
        if (stopped is not None and stopped.is_set()) or (expiry is not None and expiry <= time.time()):
            await run_db(complete_delivery, row_id, attempt, DiscordOutcome('busy'), destination)
            break
        try:
            outcome = await asyncio.wait_for(send_delivery(bot, row_id, destination, private, payload, webhook=webhook), timeout=90)
        except TimeoutError:
            outcome = DiscordOutcome('uncertain')
        except asyncio.CancelledError:
            await run_db(complete_delivery, row_id, attempt, DiscordOutcome('uncertain'), destination)
            raise
        await run_db(complete_delivery, row_id, attempt, outcome, destination)
        await run_db(metric_totals, {outcome.category: 1})
