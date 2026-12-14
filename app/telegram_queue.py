"""Durable intake and shared queue-claim primitives."""

import base64
import hmac
import json
from datetime import datetime, timedelta

from aiogram.types import Update
from cryptography.fernet import Fernet, InvalidToken
from flask import current_app
from pydantic import ValidationError
from sqlalchemy import delete, func, select, update
from sqlalchemy.dialects import mysql, postgresql, sqlite
from sqlalchemy.orm import aliased

from . import db
from .models import TelegramDelivery, TelegramInbox, TelegramRateSlot, TelegramWebhookUpdate
from .telegram_client import TelegramFailure, TelegramFileReadDeferred
from .telegram_dispatcher import dispatch_update


_ACTIVE = ('pending', 'preparing', 'processing')
_INBOX_LIMIT = 1000
_INBOX_BYTES = 32 * 1024 * 1024
_LEASE = timedelta(minutes=10)
_PREPARING_LEASE = timedelta(seconds=30)
_RETENTION = timedelta(days=7)


def bot_identity(token):
    head, sep, _ = str(token or '').strip().partition(':')
    return str(int(head)) if sep and head.isascii() and head.isdigit() and len(head) <= 20 else ''


def queue_guard(scope):
    """Serialize a short database-only enqueue or planning transaction."""
    table = TelegramRateSlot.__table__
    seed = {'bot_id': '', 'scope': f'queue:{scope}', 'available_at': 0}
    dialect = db.engine.dialect.name
    if dialect == 'sqlite':
        db.session.execute(sqlite.insert(table).values(**seed).on_conflict_do_nothing())
    elif dialect == 'postgresql':
        db.session.execute(postgresql.insert(table).values(**seed).on_conflict_do_nothing())
    else:
        db.session.execute(mysql.insert(table).values(**seed).on_duplicate_key_update(available_at=table.c.available_at))
    db.session.execute(update(table).where(table.c.bot_id == '', table.c.scope == seed['scope']).values(available_at=0))


def _cipher(secret):
    key = secret.encode() if isinstance(secret, str) else secret
    return Fernet(base64.urlsafe_b64encode(hmac.digest(key, b'gtt-telegram-inbox-v1', 'sha256')))


def _lane(kind, payload):
    event = payload[kind]
    if kind == 'callback_query':
        chat_id = ((event.get('message') or {}).get('chat') or {}).get('id')
        return f'chat:{chat_id}' if chat_id is not None else f'user:{event["from"]["id"]}'
    return f'chat:{event["chat"]["id"]}'


def enqueue_update(typed, kind, origin, bot_id):
    now = datetime.utcnow()
    db.session.rollback()
    queue_guard('inbox')
    exists = db.session.execute(select(TelegramInbox.id).where(
        TelegramInbox.bot_id == bot_id, TelegramInbox.update_id == typed.update_id,
    )).scalar_one_or_none()
    # Keep the pre-upgrade replay window without repeatedly consulting old rows.
    legacy = db.session.execute(select(TelegramWebhookUpdate.id).where(
        TelegramWebhookUpdate.update_id == typed.update_id,
        TelegramWebhookUpdate.created_at >= now - timedelta(days=1),
    )).scalar_one_or_none()
    if exists or legacy:
        db.session.rollback()
        return 'duplicate'
    count, size = db.session.execute(select(
        func.count(), func.coalesce(func.sum(func.length(TelegramInbox.payload)), 0),
    ).where(TelegramInbox.state.in_(_ACTIVE))).one()
    if count >= _INBOX_LIMIT:
        db.session.rollback()
        return 'full'
    wire = typed.model_dump(mode='json', by_alias=True, exclude_none=True)
    encrypted = _cipher(current_app.secret_key).encrypt(json.dumps(wire, ensure_ascii=False).encode())
    if size + len(encrypted) > _INBOX_BYTES:
        db.session.rollback()
        return 'full'
    row = TelegramInbox(
        bot_id=bot_id, update_id=typed.update_id, lane=_lane(kind, wire), origin=origin,
        payload=encrypted, priority=0 if kind == 'callback_query' else 1,
        available_at=now, expires_at=now + timedelta(hours=24),
    )
    db.session.add(row)
    db.session.commit()
    return 'accepted'


def reap(model, now, *, providers=None):
    scope = update(model)
    if providers is not None:
        scope = scope.where(model.provider.in_(providers))
    db.session.execute(scope.where(model.state == 'processing', model.available_at <= now).values(
        state='uncertain', error='worker_interrupted', finished_at=now, payload=None,
    ))
    expired = db.session.execute(scope.where(
        model.state.in_(('pending', 'preparing')), model.expires_at <= now,
    ).values(state='expired', error='delivery_expired', finished_at=now, payload=None)).rowcount
    cutoff = now - _RETENTION
    if model is TelegramDelivery:
        # Retain all provider outcomes for an event together. Otherwise an older
        # failure might disappear and make a partially delivered digest look sent.
        completed_keys = list(db.session.scalars(select(model.event_key).group_by(model.event_key).having(
            func.count() == func.count(model.finished_at), func.max(model.finished_at) < cutoff,
        ).limit(500)))
        if completed_keys:
            db.session.execute(delete(model).where(model.event_key.in_(completed_keys)))
    else:
        db.session.execute(delete(model).where(model.finished_at < cutoff))
    db.session.commit()
    if expired > 0:
        current_app.logger.warning('Durable queue entries expired: queue=%s count=%s', model.__tablename__, expired)


def claim(model, selection, now):
    row_id = db.session.scalar(selection.limit(1))
    if row_id is None:
        db.session.rollback()
        return None
    result = db.session.execute(update(model).where(
        model.id == row_id, model.state.in_(('pending', 'preparing')), model.available_at <= now,
        model.expires_at > now,
    ).values(state='preparing', available_at=now + _PREPARING_LEASE, attempts=model.attempts + 1))
    row = None
    if result.rowcount == 1:
        row = db.session.execute(select(model.__table__).where(model.id == row_id)).one()
    db.session.commit()
    return row


def begin(model, row_id, attempt, now):
    result = db.session.execute(update(model).where(
        model.id == row_id, model.state == 'preparing', model.attempts == attempt,
        model.available_at > now, model.expires_at > now,
    ).values(state='processing', available_at=now + _LEASE))
    db.session.commit()
    return result.rowcount == 1


def finish(model, row_id, attempt, state, *, error=None, available_at=None, commit=True, **values):
    result = db.session.execute(update(model).where(
        model.id == row_id, model.attempts == attempt, model.state.in_(('preparing', 'processing')),
    ).values(
        state=state, error=error,
        **({'available_at': available_at} if state == 'pending' else {'finished_at': datetime.utcnow(), 'payload': None}),
        **values,
    ))
    if commit:
        db.session.commit()
    return result.rowcount == 1


def process_next_update(*, callbacks_only=False):
    from .routes import _config_values_map, _handle_telegram_update
    from .telegram_responses import inbound_received, inbound_response

    now = datetime.utcnow()
    earlier = aliased(TelegramInbox)
    blocked = select(earlier.id).where(
        earlier.bot_id == TelegramInbox.bot_id, earlier.lane == TelegramInbox.lane,
        earlier.state.in_(_ACTIVE), earlier.id < TelegramInbox.id,
        (earlier.state == 'processing') | (earlier.expires_at > now),
    ).exists()
    selection = select(TelegramInbox.id).where(
        TelegramInbox.state.in_(('pending', 'preparing')), TelegramInbox.available_at <= now,
        TelegramInbox.expires_at > now, ~blocked,
    )
    if callbacks_only:
        selection = selection.where(TelegramInbox.priority == 0)
    row = claim(TelegramInbox, selection.order_by(TelegramInbox.priority, TelegramInbox.id), now)
    if row is None:
        return False
    row_id, attempt, origin = row.id, row.attempts, row.origin
    config = _config_values_map()
    db.session.rollback()
    if bot_identity(config.get('telegram_bot_token')) != row.bot_id:
        finish(TelegramInbox, row_id, attempt, 'suppressed', error='bot_changed')
        return True
    wire = None
    for key in (current_app.secret_key, *reversed(current_app.config.get('SECRET_KEY_FALLBACKS') or ())):
        try:
            wire = _cipher(key).decrypt(row.payload)
            break
        except InvalidToken:
            continue
    try:
        if wire is None:
            raise InvalidToken()
        dispatched = dispatch_update(Update.model_validate_json(wire), str(config.get('telegram_bot_username') or ''))
    except (InvalidToken, ValidationError):
        finish(TelegramInbox, row_id, attempt, 'failed', error='stored_update_unreadable')
        current_app.logger.error('Telegram inbox payload cannot be read: id=%s', row_id)
        return True
    except TelegramFailure as exc:
        finish(TelegramInbox, row_id, attempt, 'pending', error=exc.code,
               available_at=now + timedelta(seconds=min(60, 2 ** min(attempt, 6))))
        return True

    if not begin(TelegramInbox, row_id, attempt, datetime.utcnow()):
        return True
    response_context = inbound_response.set(True)
    received_context = inbound_received.set(row.expires_at - timedelta(hours=24))
    try:
        # URL builders need the authenticated ingress origin, not user cookies.
        with current_app.test_request_context('/telegram/webhook', base_url=origin, method='POST'):
            _handle_telegram_update(dispatched, config)
    except TelegramFileReadDeferred as exc:
        db.session.rollback()
        delay = max(exc.retry_after or 0, min(60, 2 ** min(attempt, 6)))
        finish(TelegramInbox, row_id, attempt, 'pending', error=exc.code,
               available_at=datetime.utcnow() + timedelta(seconds=delay))
    except Exception as exc:
        db.session.rollback()
        finish(TelegramInbox, row_id, attempt, 'uncertain', error='handler_interrupted')
        current_app.logger.error('Telegram inbox handler interrupted: id=%s type=%s', row_id, type(exc).__name__)
    else:
        finish(TelegramInbox, row_id, attempt, 'delivered')
    finally:
        inbound_response.reset(response_context)
        inbound_received.reset(received_context)
    return True
