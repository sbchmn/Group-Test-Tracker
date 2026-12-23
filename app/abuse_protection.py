"""Turnstile verification and revocable browser grants for Public Results."""

import ipaddress
import json
import secrets
from datetime import datetime, timedelta
from http.client import HTTPException
from urllib.parse import urlencode
from urllib.request import Request, urlopen

from flask import current_app, flash, has_request_context, request, session
from flask_login import current_user

from . import db
from .models import CertificateAccessGrant, NotificationConfig


TURNSTILE_VERIFY_URL = 'https://challenges.cloudflare.com/turnstile/v0/siteverify'
GRANT_SESSION_KEY = 'certificate_access_grant'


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


def configure_abuse_protection(app):
    if not app.config['TURNSTILE_ENABLED']:
        return
    required = ('TURNSTILE_SITE_KEY', 'TURNSTILE_SECRET_KEY', 'TURNSTILE_HOSTNAME')
    if any(not app.config.get(name) for name in required):
        raise RuntimeError('Turnstile requires a site key, secret key, and expected hostname.')
    if not app.testing and not app.config['RATELIMIT_STORAGE_URI'].startswith(('redis://', 'rediss://')):
        raise RuntimeError('Turnstile requires a shared Redis RATELIMIT_STORAGE_URI.')


def verify_challenge(action):
    if not current_app.config['TURNSTILE_ENABLED']:
        return True
    token = request.form.get('cf-turnstile-response', '')
    if not token or len(token) > 2048:
        flash('Complete the verification and try again.', 'warning')
        return False
    payload = {'secret': current_app.config['TURNSTILE_SECRET_KEY'], 'response': token}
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
            and result.get('hostname') == current_app.config['TURNSTILE_HOSTNAME']):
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
    if not current_app.config['TURNSTILE_ENABLED'] or not public_certificate_protection_enabled():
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
