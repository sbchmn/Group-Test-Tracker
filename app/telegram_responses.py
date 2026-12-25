"""Durable retry of operations known not to have reached Telegram."""

import json
from contextvars import ContextVar
from datetime import datetime, timedelta
from hashlib import sha256
from uuid import uuid4

from cryptography.fernet import InvalidToken
from flask import current_app
from sqlalchemy import select
from sqlalchemy.orm import aliased

from . import db
from .models import TelegramDelivery
from .telegram_client import DeliveryOutcome
from .telegram_limits import _numeric_chat
from .telegram_queue import _ACTIVE, _cipher, begin, bot_identity, claim, finish, queue_guard


PROVIDER = 'response'
inbound_response = ContextVar('telegram_inbound_response', default=False)
inbound_received = ContextVar('telegram_inbound_received', default=None)
_RETRYABLE_MUTATIONS = {'editMessageText', 'editEphemeralMessageText'}


def defer_response(method, payload, outcome, *, continuation=None, personal=False, require_interaction=False,
                   seconds=900, image_key=None):
    if not outcome.deferred and not (outcome.uncertain and method in _RETRYABLE_MUTATIONS):
        return False
    return enqueue_response(method, payload, continuation=continuation, personal=personal,
                            require_interaction=require_interaction, seconds=seconds,
                            image_key=image_key, delay=outcome.retry_after or 2, reason=outcome.code)


def enqueue_response(method, payload, *, continuation=None, personal=False, require_interaction=False,
                     seconds=900, image_key=None, delay=0, reason=None):
    from .notifications import _get_config

    bot = bot_identity(_get_config('telegram_bot_token'))
    if not bot:
        current_app.logger.warning('Telegram response cannot be queued without a configured bot: method=%s', method)
        return False
    now = datetime.utcnow()
    if delay >= seconds:
        current_app.logger.warning('Telegram response cannot be retried before expiry: method=%s', method)
        return False
    # Keep the queue bounded, without logging or storing unencrypted request bodies.
    queue_guard('response')
    outstanding = TelegramDelivery.query.filter_by(provider=PROVIDER).filter(
        TelegramDelivery.state.in_(_ACTIVE),
    ).limit(2000).count()
    if outstanding >= 2000:
        current_app.logger.error('Telegram response queue full: method=%s', method)
        return False
    chat = str(payload.get('chat_id') or '').strip().lower()
    destination = sha256((_numeric_chat(chat) or chat).encode()).hexdigest()
    wire_payload = dict(payload)
    if image_key:
        wire_payload.pop('photo' if method == 'sendPhoto' else 'animation', None)
    received = inbound_received.get() if method == 'answerCallbackQuery' else None
    wire = {
        'method': method, 'payload': wire_payload, 'personal': personal, 'require_interaction': require_interaction,
        'continuation': continuation or {}, 'image_key': image_key,
        'callback_received': received.isoformat() if received else None,
    }
    encrypted = _cipher(current_app.secret_key).encrypt(json.dumps(wire, ensure_ascii=False).encode()).decode()
    db.session.add(TelegramDelivery(
        event_key=f'response:{uuid4().hex}', provider=PROVIDER, destination=f'{bot}:{destination}', part=0,
        payload={'encrypted': encrypted, 'callback': method == 'answerCallbackQuery'},
        available_at=now + timedelta(seconds=delay), expires_at=now + timedelta(seconds=seconds),
        error=reason,
    ))
    return True


def _decode(payload):
    for key in (current_app.secret_key, *reversed(current_app.config.get('SECRET_KEY_FALLBACKS') or ())):
        try:
            return json.loads(_cipher(key).decrypt(payload['encrypted'].encode()))
        except InvalidToken:
            continue
    raise InvalidToken()


def process_next_response():
    from .assistant_runtime import REPLY_DEBUG_SETTING
    from .notifications import _telegram_api_post
    from .routes import _config_values_map
    from .storage import StorageConfigurationError, StorageUploadError, generate_result_image_presigned_url
    from .telegram_response_workflows import complete_response, response_is_current

    now = datetime.utcnow()
    delivery = TelegramDelivery
    earlier = aliased(delivery)
    # Callback answers expire quickly and have no chat message ordering dependency.
    callback = delivery.payload['callback'].as_boolean()
    blocked = select(earlier.id).where(
        earlier.provider == PROVIDER, earlier.destination == delivery.destination,
        earlier.state.in_(_ACTIVE), earlier.id < delivery.id,
        (earlier.state == 'processing') | (earlier.expires_at > now),
    ).exists()
    row = claim(delivery, select(delivery.id).where(
        delivery.provider == PROVIDER, delivery.state.in_(('pending', 'preparing')),
        delivery.available_at <= now, delivery.expires_at > now, callback | ~blocked,
    ).order_by(callback.desc(), delivery.id), now)
    if row is None:
        return False
    config = _config_values_map()
    if bot_identity(config.get('telegram_bot_token')) != row.destination.partition(':')[0]:
        finish(delivery, row.id, row.attempts, 'suppressed', error='bot_changed')
        return True
    try:
        wire = _decode(row.payload)
    except (InvalidToken, KeyError, ValueError):
        finish(delivery, row.id, row.attempts, 'failed', error='stored_response_unreadable')
        return True
    args = wire['payload']
    method = wire['method']
    continuation = wire['continuation']
    if not response_is_current(continuation):
        finish(delivery, row.id, row.attempts, 'suppressed', error='interaction_changed')
        return True
    if continuation.get('kind') == 'result_chat' and continuation.get('reply_debug'):
        if config.get(REPLY_DEBUG_SETTING) != 'true':
            args['text'] = continuation['text'][:4096]
    if wire['image_key']:
        try:
            field = 'photo' if method == 'sendPhoto' else 'animation'
            args[field] = generate_result_image_presigned_url(wire['image_key'])
        except (StorageConfigurationError, StorageUploadError):
            finish(delivery, row.id, row.attempts, 'pending', error='media_unavailable',
                   available_at=now + timedelta(seconds=30))
            return True
    if not begin(delivery, row.id, row.attempts, datetime.utcnow()):
        return True
    received = wire.get('callback_received')
    receipt_context = inbound_received.set(datetime.fromisoformat(received) if received else None)
    try:
        # Account notifications already queued before the change also need the check.
        require_interaction = wire['require_interaction'] or continuation.get('kind') == 'personal'
        outcome_ok, info = _telegram_api_post(method, args, personal=wire['personal'],
                                              require_private_interaction=require_interaction, settings=config)
    finally:
        inbound_received.reset(receipt_context)
    outcome = DeliveryOutcome.from_response(outcome_ok, info)
    if outcome.delivered:
        result = info.get('result')
        result = result if isinstance(result, dict) else {}
        message_id = result.get('ephemeral_message_id' if args.get('ephemeral_message_parameters') else 'message_id')
        creates = method in {'sendMessage', 'sendPhoto', 'sendAnimation'}
        if continuation and creates and message_id is None:
            finish(delivery, row.id, row.attempts, 'uncertain', error='message_id_missing')
        else:
            if finish(delivery, row.id, row.attempts, 'delivered', commit=False,
                      message_id=str(message_id) if message_id is not None else None) and continuation:
                complete_response(continuation, args, str(message_id) if creates else None, result)
            db.session.commit()
    elif outcome.deferred or (outcome.uncertain and method in _RETRYABLE_MUTATIONS):
        delay = max(outcome.retry_after or 0, min(60, 2 ** min(row.attempts, 6)))
        finish(delivery, row.id, row.attempts, 'pending', error=outcome.code,
               available_at=datetime.utcnow() + timedelta(seconds=delay))
    elif outcome.code == 'message_edit_unavailable' and continuation.get('bst_card_edit'):
        # If a newer card update is waiting, let it provide the replacement.
        queue_guard('response')
        newer = delivery.query.filter(delivery.provider == PROVIDER, delivery.destination == row.destination,
                                      delivery.id > row.id, delivery.state.in_(_ACTIVE)).first()
        if finish(delivery, row.id, row.attempts, 'failed', error=outcome.code, commit=False) and newer is None:
            replacement = {key: value for key, value in args.items() if key != 'message_id'}
            workflow = {key: value for key, value in continuation.items() if key != 'bst_card_edit'}
            enqueue_response('sendMessage', replacement, continuation=workflow, personal=True, require_interaction=True)
        db.session.commit()
    else:
        finish(delivery, row.id, row.attempts, 'uncertain' if outcome.uncertain else 'failed', error=outcome.code)
    return True
