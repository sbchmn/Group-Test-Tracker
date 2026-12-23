"""Turnstile verification and revocable browser grants for Public Results."""

import base64
import hmac
import ipaddress
import json
import secrets
from dataclasses import dataclass, field, replace
from datetime import datetime, timedelta
from http.client import HTTPException
from urllib.parse import urlencode
from urllib.request import Request, urlopen

from cryptography.fernet import Fernet, InvalidToken, MultiFernet
from flask import current_app, flash, has_request_context, request, session
from flask_login import current_user
from flask.sessions import SecureCookieSessionInterface
from sqlalchemy.engine import make_url

from . import db
from .models import CertificateAccessGrant, NotificationConfig


TURNSTILE_VERIFY_URL = 'https://challenges.cloudflare.com/turnstile/v0/siteverify'
GRANT_SESSION_KEY = 'certificate_access_grant'
TURNSTILE_CONFIG_KEY = 'turnstile_widget_settings'


class HTTPSCookieSessionInterface(SecureCookieSessionInterface):
    def get_cookie_secure(self, app):
        return super().get_cookie_secure(app) or (has_request_context() and request.is_secure)


@dataclass(frozen=True)
class TurnstileSettings:
    enabled: bool
    site_key: str
    secret_key: str = field(repr=False)
    hostname: str


def _turnstile_cipher():
    keys = [current_app.secret_key, *(current_app.config.get('SECRET_KEY_FALLBACKS') or ())]
    return MultiFernet([
        Fernet(base64.urlsafe_b64encode(hmac.digest(
            key.encode() if isinstance(key, str) else key, b'gtt-turnstile-secret-v1', 'sha256',
        )))
        for key in keys
    ])


def turnstile_settings():
    if TURNSTILE_CONFIG_KEY in request.environ:
        return request.environ[TURNSTILE_CONFIG_KEY]
    config = current_app.config
    saved = NotificationConfig.query.filter_by(key=TURNSTILE_CONFIG_KEY).first()
    if saved is None:
        settings = TurnstileSettings(config['TURNSTILE_ENABLED'], config['TURNSTILE_SITE_KEY'],
                                     config['TURNSTILE_SECRET_KEY'], config['TURNSTILE_HOSTNAME'])
    else:
        try:
            values = json.loads(saved.value)
            encrypted = values['secret']
            try:
                secret = _turnstile_cipher().decrypt(encrypted.encode()).decode() if encrypted else ''
            except (InvalidToken, UnicodeError):
                secret = ''
            settings = TurnstileSettings(values['enabled'], values['site_key'], secret, values['hostname'])
        except (KeyError, TypeError, ValueError):
            # Invalid persisted settings must not silently disable verification.
            settings = TurnstileSettings(True, '', '', '')
    request.environ[TURNSTILE_CONFIG_KEY] = settings
    return settings


def save_turnstile_settings(settings):
    row = NotificationConfig.query.filter_by(key=TURNSTILE_CONFIG_KEY).first() or NotificationConfig(
        key=TURNSTILE_CONFIG_KEY,
    )
    row.value = json.dumps({
        'enabled': settings.enabled, 'site_key': settings.site_key, 'hostname': settings.hostname,
        'secret': _turnstile_cipher().encrypt(settings.secret_key.encode()).decode() if settings.secret_key else '',
    })
    db.session.add(row)


def active_turnstile_settings():
    settings = turnstile_settings()
    return replace(settings, enabled=False) if current_app.config['TURNSTILE_FORCE_DISABLED'] else settings


def turnstile_site_key():
    settings = active_turnstile_settings()
    return settings.site_key if settings.enabled else ''


def shared_rate_limits_available():
    config = current_app.config
    uri = config['RATELIMIT_STORAGE_URI']
    if current_app.testing and not config['RATELIMIT_ENABLED']:
        return True
    return config['RATELIMIT_ENABLED'] and (
        uri.startswith(('redis://', 'rediss://'))
        or (uri == 'gtm-db://' and (current_app.testing
                                   or make_url(config['SQLALCHEMY_DATABASE_URI']).get_backend_name() in {
                                       'postgresql', 'mysql',
                                   }))
    )


def rate_identity():
    if current_user.is_authenticated:
        return f'user:{current_user.id}'
    address = request.remote_addr or ''
    try:
        ip = ipaddress.ip_address(address)
    except ValueError:
        return 'ip:unknown'
    if isinstance(ip, ipaddress.IPv6Address) and ip.ipv4_mapped:
        ip = ip.ipv4_mapped
    if ip.version == 6:
        ip = ipaddress.ip_network(f'{ip}/64', strict=False).network_address
    return f'ip:{ip}'


def verify_challenge(action):
    settings = active_turnstile_settings()
    if not settings.enabled:
        return True
    if not all((settings.site_key, settings.secret_key, settings.hostname)) or not shared_rate_limits_available():
        flash('Verification is temporarily unavailable. Ask an administrator to check the Turnstile settings.', 'warning')
        return False
    token = request.form.get('cf-turnstile-response', '')
    if not token or len(token) > 2048:
        flash('Complete the verification and try again.', 'warning')
        return False
    payload = {'secret': settings.secret_key, 'response': token}
    verification = Request(TURNSTILE_VERIFY_URL, data=urlencode(payload).encode('ascii'))
    try:
        with urlopen(verification, timeout=4) as response:
            result = json.loads(response.read(8192))
    except (OSError, HTTPException, ValueError):
        current_app.logger.warning('Turnstile verification service unavailable')
        flash('Verification is temporarily unavailable. Try again shortly.', 'warning')
        return False
    if (isinstance(result, dict) and result.get('success') is True
            and result.get('action') == action
            and result.get('hostname') == settings.hostname):
        return True
    flash('Verification expired or could not be confirmed. Try again.', 'warning')
    return False


def _viewer_identity():
    return current_user.get_id() if current_user.is_authenticated else 'guest'


def public_certificate_protection_enabled():
    key = 'public_results_certificate_protection'
    if has_request_context() and key in request.environ:
        return request.environ[key]
    row = NotificationConfig.query.filter_by(key=key).first()
    enabled = row is None or row.value != 'disabled'
    if has_request_context():
        request.environ[key] = enabled
    return enabled


def certificate_granted():
    if not active_turnstile_settings().enabled or not public_certificate_protection_enabled():
        return True
    if 'gtm.certificate_granted' not in request.environ:
        key = session.get(GRANT_SESSION_KEY)
        grant = db.session.get(CertificateAccessGrant, key) if key else None
        request.environ['gtm.certificate_granted'] = bool(
            grant and grant.viewer == _viewer_identity() and grant.expires_at > datetime.utcnow(),
        )
    return request.environ['gtm.certificate_granted']


def revoke_certificate_grant():
    key = session.pop(GRANT_SESSION_KEY, None)
    if key:
        db.session.query(CertificateAccessGrant).filter_by(id=key).delete()
        db.session.commit()
    request.environ.pop('gtm.certificate_granted', None)


def grant_certificate_access():
    revoke_certificate_grant()
    key = secrets.token_urlsafe(32)
    db.session.add(CertificateAccessGrant(
        id=key, viewer=_viewer_identity(),
        expires_at=datetime.utcnow() + timedelta(minutes=current_app.config['CERTIFICATE_GRANT_MINUTES']),
    ))
    db.session.commit()
    session[GRANT_SESSION_KEY] = key
    request.environ['gtm.certificate_granted'] = True


def purge_expired_grants():
    CertificateAccessGrant.query.filter(CertificateAccessGrant.expires_at <= datetime.utcnow()).delete()
    db.session.commit()
