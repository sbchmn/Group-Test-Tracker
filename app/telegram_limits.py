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
           'deleteEphemeralMessage', 'pinChatMessage', 'setChatMemberTag'}
_PRIVATE_FAILURES = {'destination_blocked', 'destination_not_started', 'destination_unavailable'}
_CHAT_FAILURES = {'bot_removed', 'destination_unavailable'}
_PERMANENT = -1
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
    bot_id, separator, secret = token.partition(':')
    if not separator or not secret or not bot_id.isascii() or not bot_id.isdigit() or len(bot_id) > 20:
        raise TelegramFailure('credentials_invalid', 'Telegram bot credentials are invalid.')
    return str(int(bot_id)), hashlib.sha256(token.encode()).hexdigest()


def _destination(chat_id):
    return hashlib.sha256(str(chat_id).strip().lower().encode()).hexdigest()


def _numeric_chat(value):
    value = str(value).strip()
    if value.lstrip('-').isascii() and value.lstrip('-').isdigit() and len(value) <= 17:
        try:
            number = int(value)
        except ValueError:
            return None
        if 0 < abs(number) < 2**52:
            return str(number)
    return None


def _stored(operation, bot_id):
    try:
        return _transaction(bot_id, operation)
    except SQLAlchemyError:
        raise TelegramFailure('rate_storage_unavailable', 'Telegram rate storage is unavailable.') from None


def canonical_chat(token, chat_id, resolve_alias=None):
    bot_id, _ = _identity(token)
    numeric = _numeric_chat(chat_id)
    if numeric is None:
        alias = str(chat_id).strip().lower()
        if not alias.startswith('@') or resolve_alias is None:
            raise TelegramFailure('invalid_destination', 'Use a numeric chat ID or a resolvable public chat alias.')
        key = _destination(alias)
        pinned, expires = _stored(lambda conn: (_at(conn, bot_id, f'alias:{key}'),
                                                _at(conn, bot_id, f'alias-ttl:{key}')), bot_id)
        numeric = _numeric_chat(int(pinned)) if pinned and expires > time() else None
        if numeric is None:
            numeric = _numeric_chat(resolve_alias(alias))
            if numeric is None:
                raise TelegramFailure('invalid_destination', 'Telegram did not resolve this chat alias.')
            if pinned and int(pinned) != int(numeric):
                raise TelegramFailure('alias_changed', 'Telegram reassigned the alias. Configure the numeric chat ID.')

            def cache(conn):
                existing = _at(conn, bot_id, f'alias:{key}')
                if existing and int(existing) != int(numeric):
                    raise TelegramFailure('alias_changed', 'Telegram reassigned the alias. Configure the numeric chat ID.')
                _set(conn, bot_id, f'alias:{key}', int(numeric))
                _set(conn, bot_id, f'alias-ttl:{key}', time() + 300)

            _stored(cache, bot_id)

    def follow(conn):
        destination = numeric
        seen = set()
        while destination not in seen and len(seen) < 8:
            seen.add(destination)
            moved = _at(conn, bot_id, f'moved:{_destination(destination)}')
            if not moved:
                return destination
            destination = str(int(moved))
        raise TelegramFailure('invalid_destination', 'Telegram chat migration could not be resolved.')

    return _stored(follow, bot_id)


def configured_chat_moves(token, chat_ids):
    bot_id, _ = _identity(token)
    if not chat_ids:
        return {}
    destinations = {f'moved:{_destination(chat)}': chat for chat in chat_ids}
    table = TelegramRateSlot.__table__

    def lookup(conn):
        rows = conn.execute(select(table.c.scope, table.c.available_at).where(
            table.c.bot_id == bot_id, table.c.scope.like('moved:%'),
        ))
        return {destinations[scope]: str(int(target)) for scope, target in rows if scope in destinations}

    return _stored(lookup, bot_id)


def has_private_interaction(token, chat_id):
    bot_id, _ = _identity(token)
    numeric = _numeric_chat(chat_id)
    if not numeric:
        return False
    scope = f'allowed:{_destination(numeric)}'
    return bool(_stored(lambda conn: _at(conn, bot_id, scope), bot_id))


def observe_chat(token, chat_id, chat_type, *, private_interaction=False, membership=None, old_membership=None,
                 migrate_to=None, observed_at=None):
    bot_id, _ = _identity(token)
    numeric = _numeric_chat(chat_id)
    if not numeric:
        return
    key = _destination(numeric)
    new_status = (membership or {}).get('status')
    moved = _numeric_chat(migrate_to)
    observed_at = time() if observed_at is None else observed_at

    def record(conn):
        if moved and moved.startswith('-') and numeric.startswith('-') and moved != numeric:
            _set(conn, bot_id, f'moved:{key}', int(moved))
        if observed_at < _at(conn, bot_id, f'observed:{key}'):
            return
        if private_interaction or new_status:
            _set(conn, bot_id, f'observed:{key}', observed_at)
        if chat_type == 'private':
            if new_status in {'left', 'kicked'}:
                _set(conn, bot_id, f'private:{key}', _PERMANENT)
                _set(conn, bot_id, f'allowed:{key}', 0)
            elif private_interaction:
                _set(conn, bot_id, f'private:{key}', 0)
                _set(conn, bot_id, f'allowed:{key}', 1)
        elif new_status in {'left', 'kicked'}:
            _set(conn, bot_id, f'chat:{key}', _PERMANENT)
        elif new_status and membership != old_membership:
            _set(conn, bot_id, f'chat:{key}', 0)
            for method in _MUTATE | MESSAGE_CREATION_METHODS:
                _set(conn, bot_id, f'perm:{method}:{key[:40]}', 0)

    _stored(record, bot_id)


def confirm_bot_permissions(token, chat_id, member):
    bot_id, _ = _identity(token)
    numeric = _numeric_chat(chat_id)
    if not numeric or not numeric.startswith('-') or str((member.get('user') or {}).get('id')) != bot_id:
        return
    status = member.get('status')
    if status not in {'creator', 'administrator', 'member'}:
        return
    key = _destination(numeric)

    def restore(conn):
        _set(conn, bot_id, f'chat:{key}', 0)
        methods = set()
        if status == 'creator':
            methods.update(_MUTATE | MESSAGE_CREATION_METHODS)
        elif status == 'administrator':
            if member.get('can_delete_messages'):
                methods.update({'deleteMessage', 'deleteEphemeralMessage'})
            if member.get('can_pin_messages') or member.get('can_edit_messages'):
                methods.add('pinChatMessage')
            if member.get('can_manage_tags'):
                methods.add('setChatMemberTag')
            if member.get('can_post_messages') or 'can_post_messages' not in member:
                methods.update(MESSAGE_CREATION_METHODS)
        for method in methods:
            _set(conn, bot_id, f'perm:{method}:{key[:40]}', 0)
        _set(conn, bot_id, f'observed:{key}', time())

    _stored(restore, bot_id)


def reserve_telegram_call(token, method, payload, *, personal=False, require_private_interaction=False,
                          bot_rate=20, group_rate=15, wait_budget=None):
    bot_id, credential = _identity(token)
    chat_id = str(payload.get('chat_id') or '').strip().lower()
    destination = _destination(chat_id)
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
        if _at(conn, bot_id, f'credential:{credential}') and method not in {'getMe', 'getWebhookInfo'}:
            raise TelegramFailure('credentials_invalid', 'Telegram credentials are suspended. Check the bot token.')
        if chat_id and _at(conn, bot_id, f'chat:{destination}') < 0 and method != 'getChatMember':
            raise TelegramFailure('destination_suppressed', 'The bot is unavailable in this Telegram chat.')
        if _at(conn, bot_id, f'perm:{method}:{destination[:40]}') < 0:
            raise TelegramFailure('permission_denied', 'Telegram chat permissions prevent this operation.')
        if personal and _at(conn, bot_id, f'private:{destination}'):
            raise TelegramFailure('destination_suppressed', 'Telegram private delivery is unavailable.')
        if require_private_interaction and not _at(conn, bot_id, f'allowed:{destination}'):
            raise TelegramFailure('destination_not_started', 'This user has not initiated private interaction with this bot.')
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
    if wait_budget is None:
        wait_budget = 4.25 if method in MESSAGE_CREATION_METHODS else 0.5
    deadline = monotonic() + wait_budget
    try:
        while delay := _transaction(bot_id, reserve):
            if monotonic() + delay > deadline:
                raise TelegramFailure('locally_rate_limited', 'Telegram operation exceeded its local wait budget.',
                                      retry_after=max(1, ceil(delay)))
            sleep(delay)
    except SQLAlchemyError:
        raise TelegramFailure('rate_storage_unavailable', 'Telegram rate storage is unavailable.') from None


def record_telegram_failure(token, payload, failure, personal=False, method=None):
    bot_id, credential = _identity(token)
    chat_id = str(payload.get('chat_id') or '').strip()
    destination = _destination(chat_id)
    if failure.code == 'flood_control' and failure.retry_after is not None:
        scope, seconds = 'pause', failure.retry_after
    elif failure.code == 'credentials_invalid':
        scope, seconds = f'credential:{credential}', None
    elif chat_id.isdigit() and failure.code in _PRIVATE_FAILURES:
        scope, seconds = f'private:{destination}', None
    elif chat_id and failure.code in _CHAT_FAILURES:
        scope, seconds = f'chat:{destination}', None
    elif chat_id and method in _MUTATE | MESSAGE_CREATION_METHODS and failure.code == 'permission_denied':
        scope, seconds = f'perm:{method}:{destination[:40]}', None
    else:
        return

    def record(conn):
        _set(conn, bot_id, scope, _PERMANENT if seconds is None else max(_at(conn, bot_id, scope), time() + seconds))
        if scope.startswith('private:'):
            _set(conn, bot_id, f'allowed:{destination}', 0)
        if scope.startswith(('private:', 'chat:', 'perm:')):
            _set(conn, bot_id, f'observed:{destination}', time())

    _stored(record, bot_id)


def clear_credential_failure(token):
    bot_id, credential = _identity(token)
    _stored(lambda conn: _set(conn, bot_id, f'credential:{credential}', 0), bot_id)
