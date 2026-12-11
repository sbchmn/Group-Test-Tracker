"""Short-lived, cross-process reservations for Telegram API calls."""

import hashlib
from math import ceil
from threading import Lock
from time import monotonic, sleep, time

from flask import current_app
from sqlalchemy import create_engine, select
from sqlalchemy.dialects import mysql, postgresql
from sqlalchemy.exc import IntegrityError, SQLAlchemyError
from sqlalchemy.pool import NullPool, StaticPool

from . import db
from .models import TelegramRateSlot
from .telegram_client import TelegramFailure


MESSAGE_CREATION_METHODS = frozenset({'sendMessage', 'sendPhoto', 'sendAnimation'})
_MUTATE = {'editMessageText', 'editEphemeralMessageText', 'deleteMessage',
           'deleteEphemeralMessage', 'pinChatMessage'}
_PRIVATE_FAILURES = {'destination_blocked', 'destination_not_started', 'destination_unavailable'}
_sqlite_lock = Lock()


def _engine():
    engine = db.engine
    if engine.dialect.name != 'sqlite':
        return engine
    # SQLite cannot commit a rate reservation while the workflow already owns
    # the main database write lock. File-backed installs share a dedicated sidecar.
    with _sqlite_lock:
        sidecar = current_app.extensions.get('telegram_rate_engine')
        if sidecar is None:
            if engine.url.database not in (None, '', ':memory:'):
                sidecar = create_engine(engine.url.set(database=f'{engine.url.database}.telegram-rate'),
                                        poolclass=NullPool)
            else:
                # Individual test/dev databases with no durable main storage.
                sidecar = create_engine('sqlite://', connect_args={'check_same_thread': False},
                                        poolclass=StaticPool)
            with sidecar.begin() as conn:
                conn.exec_driver_sql('BEGIN IMMEDIATE')
                TelegramRateSlot.__table__.create(conn, checkfirst=True)
            current_app.extensions['telegram_rate_engine'] = sidecar
    return sidecar


def _at(conn, bot_id, scope):
    table = TelegramRateSlot.__table__
    return conn.execute(select(table.c.available_at).where(
        table.c.bot_id == bot_id, table.c.scope == scope,
    )).scalar_one_or_none() or 0


def _set(conn, bot_id, scope, timestamp):
    table = TelegramRateSlot.__table__
    updated = conn.execute(table.update().where(
        table.c.bot_id == bot_id, table.c.scope == scope,
    ).values(available_at=timestamp))
    if not updated.rowcount:
        conn.execute(table.insert().values(bot_id=bot_id, scope=scope, available_at=timestamp))


def _transaction(bot_id, operation):
    table = TelegramRateSlot.__table__
    engine = _engine()
    for attempt in range(2):
        try:
            # The Python lock also protects the single in-memory SQLite connection.
            if engine.dialect.name == 'sqlite':
                with _sqlite_lock, engine.begin() as conn:
                    conn.exec_driver_sql('BEGIN IMMEDIATE')
                    return operation(conn)
            with engine.begin() as conn:
                seed = {'bot_id': bot_id, 'scope': 'pause', 'available_at': 0}
                if engine.dialect.name == 'postgresql':
                    conn.execute(postgresql.insert(table).values(**seed).on_conflict_do_nothing())
                elif engine.dialect.name in {'mysql', 'mariadb'}:
                    conn.execute(mysql.insert(table).values(**seed).on_duplicate_key_update(
                        available_at=table.c.available_at,
                    ))
                guard = conn.execute(select(table.c.available_at).where(
                    table.c.bot_id == bot_id, table.c.scope == 'pause',
                ).with_for_update()).scalar_one_or_none()
                if guard is None:
                    conn.execute(table.insert().values(bot_id=bot_id, scope='pause', available_at=0))
                return operation(conn)
        except IntegrityError:
            if attempt:
                raise


def _identity(token):
    bot_id, _, _ = token.partition(':')
    if not bot_id.isascii() or not bot_id.isdigit() or len(bot_id) > 20:
        raise TelegramFailure('credentials_invalid', 'Telegram bot credentials are invalid.')
    return str(int(bot_id)), hashlib.sha256(token.encode()).hexdigest()


def reserve_telegram_call(token, method, payload, *, personal=False, bot_rate=20, group_rate=15):
    bot_id, credential = _identity(token)
    chat_id = str(payload.get('chat_id') or '').strip().lower()
    destination = hashlib.sha256(chat_id.encode()).hexdigest()
    if method in MESSAGE_CREATION_METHODS:
        group_interval = 60 / group_rate
        scopes = [('send', 1 / bot_rate),
                  (f'send:{destination}', 1 if chat_id.isascii() and chat_id.isdigit() else group_interval)]
    elif method in _MUTATE:
        scopes = [('mutate', 0.10), (f'mutate:{destination}', 0.25)]
    elif method == 'answerCallbackQuery':
        scopes = [('callback', 0.05)]
    else:
        scopes = [('other', 0.05)]

    def reserve(conn):
        now = time()
        if _at(conn, bot_id, f'credential:{credential}') > now:
            raise TelegramFailure('credentials_invalid', 'Telegram credentials are suspended. Check the bot token.')
        if personal and _at(conn, bot_id, f'private:{destination}') > now:
            raise TelegramFailure('destination_suppressed', 'Telegram private delivery is temporarily unavailable.')
        pause = _at(conn, bot_id, 'pause') - now
        if pause > 0:
            raise TelegramFailure('flood_control', 'Telegram delivery is paused.', retry_after=ceil(pause))
        available = max(_at(conn, bot_id, scope) for scope, _ in scopes)
        if available > now:
            return available - now
        for scope, interval in scopes:
            _set(conn, bot_id, scope, now + interval)
        return 0

    # Do not reserve future slots: callback requests and other chats can still
    # acquire capacity while a request waits, and failed callers leave no backlog.
    deadline = monotonic() + (4.25 if method in MESSAGE_CREATION_METHODS else 0.5)
    try:
        while delay := _transaction(bot_id, reserve):
            if monotonic() + delay > deadline:
                raise TelegramFailure('locally_rate_limited', 'Telegram operation exceeded its local wait budget.')
            sleep(delay)
    except SQLAlchemyError:
        raise TelegramFailure('rate_storage_unavailable', 'Telegram rate storage is unavailable.') from None


def record_telegram_failure(token, payload, failure, personal=False):
    bot_id, credential = _identity(token)
    if failure.retry_after is not None:
        scope, seconds = 'pause', failure.retry_after
    elif failure.code == 'credentials_invalid':
        scope, seconds = f'credential:{credential}', 24 * 3600
    elif personal and failure.code in _PRIVATE_FAILURES:
        destination = hashlib.sha256(str(payload['chat_id']).encode()).hexdigest()
        scope, seconds = f'private:{destination}', 24 * 3600
    else:
        return

    def record(conn):
        _set(conn, bot_id, scope, max(_at(conn, bot_id, scope), time() + seconds))

    try:
        _transaction(bot_id, record)
    except SQLAlchemyError:
        raise TelegramFailure('rate_storage_unavailable', 'Telegram rate storage is unavailable.') from None
