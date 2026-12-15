"""Plan durable broadcast parts and deliver each provider independently."""

import html
import math
from datetime import datetime, timedelta

from flask import current_app
from sqlalchemy import select, update
from sqlalchemy.orm import aliased

from . import db
from .discord_delivery import discord_queue_room, token_fingerprint, valid_snowflake, webhook_config, webhook_destination
from .models import RootOutbox, TelegramDelivery, TelegramStatusDigestEvent
from .notifications import (
    _build_discord_message_payloads, _parse_telegram_channel_target,
    _root_status_text, _telegram_api_post, discord_webhook_username, root_plain_text,
)
from .root_bridge import BRIDGE_STATUS_CHANNEL_KEY
from .saas import subscription_access_allowed
from .telegram_batching import batch_announcement, plain_html
from .telegram_client import DeliveryOutcome, TelegramFailure
from .telegram_limits import canonical_chat
from .telegram_queue import _ACTIVE, begin, bot_identity, claim, finish, queue_guard


_TTL = timedelta(hours=24)
def _setting(config, name):
    return str(config.get(name) or '').strip()


def status_targets(config):
    result = {}
    telegram = _setting(config, 'telegram_status_chat_id')
    telegram_bot = bot_identity(config.get('telegram_bot_token'))
    if telegram and telegram_bot:
        result['telegram'] = f'{telegram_bot}:{telegram}'
    discord = _setting(config, 'discord_status_channel_id')
    discord_token = _setting(config, 'discord_bot_token')
    if subscription_access_allowed('discord_bot') and _setting(config, 'discord_outbound_suspended') != 'true':
        if discord_token and valid_snowflake(discord):
            result['discord'] = f'{token_fingerprint(discord_token)}:{discord}'
        elif not discord_token and (webhook := webhook_config(config.get('discord_webhook_url'))):
            result['disc_hook'] = f'{token_fingerprint(webhook)}:{webhook_destination(webhook)}'
    root = _setting(config, BRIDGE_STATUS_CHANNEL_KEY)
    if root:
        result['root'] = root
    return result


def _unchanged_target(row, configured, config):
    if configured == row.destination:
        return True
    if not configured or row.provider != 'telegram':
        return False
    old_bot, old_dest = row.destination.split(':', 1)
    new_bot, new_dest = configured.split(':', 1)
    old, old_topic = _parse_telegram_channel_target(old_dest)
    new, new_topic = _parse_telegram_channel_target(new_dest)
    if old_bot != new_bot or old_topic is not None or new_topic is not None:
        return False
    try:
        return canonical_chat(config['telegram_bot_token'], old) == canonical_chat(config['telegram_bot_token'], new)
    except TelegramFailure:
        return False


def add_broadcast(key, targets, lines, mentions, participant_line, buttons, created_at, *, plain=False):
    now = datetime.utcnow()
    all_mentions = participant_line(' '.join(mentions)) if mentions else ''
    body = '\n'.join([*lines, '', all_mentions]).strip()
    for provider, destination in targets.items():
        if provider == 'telegram':
            chat, thread = _parse_telegram_channel_target(destination.split(':', 1)[1])
            payloads = []
            telegram_lines = [html.escape(line) for line in lines] if plain else lines
            for text, actions in batch_announcement(telegram_lines, mentions, participant_line, buttons):
                payload = {'chat_id': chat, 'text': plain_html(text) if plain else text}
                if not plain:
                    payload['parse_mode'] = 'HTML'
                if thread is not None:
                    payload['message_thread_id'] = thread
                if actions:
                    payload['reply_markup'] = {'inline_keyboard': [
                        [{'text': button['label'][:64], 'url': button['url']} for button in actions[i:i + 8]]
                        for i in range(0, len(actions), 8)
                    ]}
                payloads.append(payload)
        elif provider == 'discord':
            overflow = [f"{button['label']}: {button['url']}" for button in buttons[25:]]
            payloads = _build_discord_message_payloads('\n'.join([body, *overflow]))
            if payloads and buttons:
                payloads[-1]['components'] = [{
                    'type': 1, 'components': [
                        {'type': 2, 'style': 5, 'label': button['label'][:80], 'url': button['url']}
                        for button in buttons[i:min(i + 5, 25)]
                    ],
                } for i in range(0, min(len(buttons), 25), 5)]
        elif provider == 'disc_hook':
            payloads = [{**part, 'username': discord_webhook_username()}
                        for part in _build_discord_message_payloads(_root_status_text(body, buttons))]
        else:
            text = root_plain_text(_root_status_text(body, buttons))
            payloads = _build_discord_message_payloads(text)
        error = None
        if provider in {'discord', 'disc_hook'} and payloads and not discord_queue_room(len(payloads)):
            payloads, error = [], 'queue_full'
        for part, payload in enumerate(payloads or [None]):
            db.session.add(TelegramDelivery(
                event_key=key, provider=provider, part=part, destination=destination, payload=payload,
                created_at=created_at, available_at=now, expires_at=created_at + _TTL,
                state='pending' if payload else 'failed', error=None if payload else error or 'empty_broadcast',
                finished_at=None if payload else now,
            ))


def plan_next_digest():
    from .routes import _config_values_map, _render_status_digest

    now = datetime.utcnow()
    queue_guard('digest')
    event = TelegramStatusDigestEvent
    pending = select(event).where(event.delivery_key.is_(None), event.due_at <= now).order_by(event.due_at, event.id)
    first = db.session.scalar(pending.limit(1))
    if first is None:
        db.session.rollback()
        return False
    events = [first]
    if not first.window_bucket.startswith('single:'):
        candidates = db.session.scalars(pending.where(
            event.chat_id == first.chat_id, event.window_bucket == first.window_bucket,
        ).limit(50))
        events = sorted((item for item in candidates if item.targets == first.targets), key=lambda item: item.id)
    key = f'digest:{first.id}'
    lines, mentions, participant_line, buttons = _render_status_digest(events, _config_values_map())
    add_broadcast(key, first.targets, lines, mentions, participant_line, buttons, first.created_at)
    for item in events:
        item.delivery_key = key
    db.session.commit()
    return True


def reconcile_digests(now):
    event = TelegramStatusDigestEvent
    delivery = TelegramDelivery
    parts = select(delivery.id).where(delivery.event_key == event.delivery_key)
    db.session.execute(update(event).where(
        event.sent_at.is_(None), event.delivery_key.is_not(None),
        parts.exists(), ~parts.where(delivery.state != 'delivered').exists(),
    ).values(sent_at=now))
    db.session.commit()


def process_next_delivery():
    from .routes import _config_values_map

    now = datetime.utcnow()
    earlier = aliased(TelegramDelivery)
    blocked = select(earlier.id).where(
        earlier.event_key == TelegramDelivery.event_key, earlier.provider == TelegramDelivery.provider,
        earlier.part < TelegramDelivery.part, earlier.state.in_(_ACTIVE),
    ).exists()
    row = claim(TelegramDelivery, select(TelegramDelivery.id).where(
        TelegramDelivery.provider.in_(('telegram', 'root')),
        TelegramDelivery.state.in_(('pending', 'preparing')), TelegramDelivery.available_at <= now,
        TelegramDelivery.expires_at > now, ~blocked,
    ).order_by(TelegramDelivery.id), now)
    if row is None:
        return False
    config = _config_values_map()
    db.session.rollback()
    if not _unchanged_target(row, status_targets(config).get(row.provider), config):
        finish(TelegramDelivery, row.id, row.attempts, 'suppressed', error='destination_changed')
        return True
    if row.provider == 'root':
        # The provider handoff and completion are in the same database transaction.
        if finish(TelegramDelivery, row.id, row.attempts, 'delivered', commit=False):
            db.session.add(RootOutbox(
                channel_id=row.destination, body=row.payload['content'],
                event_key=f'announcement:{row.event_key}:{row.part}',
            ))
        db.session.commit()
        return True
    if not begin(TelegramDelivery, row.id, row.attempts, datetime.utcnow()):
        return True
    if str(row.payload.get('chat_id') or '').isdigit():
        ok, info = _telegram_api_post('sendMessage', row.payload, personal=True,
                                      require_private_interaction=True, settings=config)
    else:
        ok, info = _telegram_api_post('sendMessage', row.payload, settings=config)
    if ok:
        message_id = info.get('result', info).get('message_id')
        finish(TelegramDelivery, row.id, row.attempts, 'delivered',
               message_id=str(message_id)[:40] if message_id is not None else None)
    else:
        code = info.get('error', 'provider_rejected')
        if DeliveryOutcome.from_response(False, info).deferred:
            requested = info.get('retry_after')
            retry = requested if isinstance(requested, (int, float)) and math.isfinite(requested) else 0
            now = datetime.utcnow()
            remaining = (row.expires_at - now).total_seconds()
            delay = min(max(retry, min(60, 2 ** min(row.attempts, 6))), max(0, remaining))
            finish(TelegramDelivery, row.id, row.attempts, 'pending', error=code,
                   available_at=now + timedelta(seconds=delay))
        else:
            finish(TelegramDelivery, row.id, row.attempts,
                   'uncertain' if code == 'uncertain' else 'failed', error=code)
            current_app.logger.warning('Status delivery ended: id=%s provider=%s category=%s', row.id, row.provider, code)
    return True


def add_new_test_broadcast(test, message_text, config):
    add_broadcast(f'new-test:{test.id}', status_targets(config), [message_text], [],
                  str, [], datetime.utcnow(), plain=True)
