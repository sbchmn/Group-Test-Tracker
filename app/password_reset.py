"""Stateless, short-lived reset links bound to current account credentials."""

import hashlib
import hmac
import json
from urllib.parse import urlsplit

from flask import current_app, url_for
from itsdangerous import BadData, URLSafeTimedSerializer

from .links import safe_http_url


RESET_MAX_AGE_SECONDS = 30 * 60
RESET_BOUND_FIELDS = (
    'password_hash', 'session_epoch', 'email', 'telegram_user_id', 'telegram_chat_id', 'discord_user_id',
)


def _serializer():
    return URLSafeTimedSerializer(current_app.secret_key, salt='group-test-password-reset-v1',
                                  signer_kwargs={'digest_method': hashlib.sha256})


def _fingerprint(user):
    key = current_app.secret_key
    if isinstance(key, str):
        key = key.encode()
    state = json.dumps([user.id, *(getattr(user, field) for field in RESET_BOUND_FIELDS)]).encode()
    return hmac.digest(key, b'password-reset-account-v1\0' + state, 'sha256').hex()


def reset_link(user, base_url):
    safe_base_url = safe_http_url(base_url)
    if not safe_base_url or any(character in safe_base_url for character in "\"'<>\\"):
        return None
    parsed = urlsplit(safe_base_url)
    if (parsed.scheme != 'https' or parsed.username is not None or parsed.password is not None
            or parsed.query or parsed.fragment):
        return None
    token = _serializer().dumps([user.id, _fingerprint(user)])
    # A fragment keeps the credential out of HTTP request URLs and proxy access logs.
    return f"{safe_base_url.rstrip('/')}{url_for('main.complete_password_reset')}#{token}"


def read_reset_token(token):
    try:
        claims = _serializer().loads(token, max_age=RESET_MAX_AGE_SECONDS)
    except BadData:
        return None
    if (isinstance(claims, list) and len(claims) == 2 and type(claims[0]) is int
            and isinstance(claims[1], str)):
        return claims[0], claims[1]
    return None


def reset_token_matches(user, fingerprint):
    return hmac.compare_digest(_fingerprint(user), fingerprint)
