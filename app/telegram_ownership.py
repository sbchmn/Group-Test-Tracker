"""Fence outbound calls when another database has taken over the bot webhook."""

from hashlib import sha256
from time import time
from urllib.parse import parse_qsl, urlencode, urlsplit, urlunsplit

from flask import current_app

from .telegram_client import TelegramFailure
from .telegram_limits import _at, _identity, _set, _stored


SETTING = 'telegram_registered_webhook_owner'
_MARKER = 'gtt_instance'
_CHECK_SECONDS = 5


def owned_webhook_url(url, marker):
    parts = urlsplit(url)
    query = [(key, value) for key, value in parse_qsl(parts.query, keep_blank_values=True) if key != _MARKER]
    query.append((_MARKER, marker))
    return urlunsplit(parts._replace(query=urlencode(query), fragment=''))


def ownership_scope(configured_url, credential):
    return f'owner:{sha256((credential + configured_url).encode()).hexdigest()}'


def record_webhook_observation(token, configured_url, matched, *, cache=False):
    if not configured_url:
        return
    bot, credential = _identity(token)
    stamp = time()
    scope = ownership_scope(configured_url, credential)

    def store(conn):
        _set(conn, bot, f'observed:{scope}', stamp if matched else -stamp)
        if cache:
            until = stamp + _CHECK_SECONDS
            _set(conn, bot, scope, until if matched else -until)

    _stored(store, bot)


def verify_webhook_owner(token, configured_url, probe):
    if current_app.testing and not configured_url:
        return
    if not configured_url:
        raise TelegramFailure('webhook_owner_unverified', 'Register this deployment\'s Telegram webhook before sending.')
    bot, credential = _identity(token)
    scope = ownership_scope(configured_url, credential)
    now = time()
    cached = _stored(lambda conn: _at(conn, bot, scope), bot)
    if cached > now:
        return
    if cached < -now:
        raise TelegramFailure('webhook_owner_unverified', 'Telegram webhook ownership does not match this deployment.')
    try:
        remote = probe()
    except TelegramFailure as exc:
        if exc.code == 'uncertain':
            raise TelegramFailure('busy', 'Telegram webhook ownership could not be verified yet.') from None
        raise
    matched = isinstance(remote, dict) and remote.get('url') == configured_url
    record_webhook_observation(token, configured_url, matched, cache=True)
    if not matched:
        raise TelegramFailure('webhook_owner_unverified', 'Telegram webhook ownership does not match this deployment.')
