"""Canonical application links for notifications and worker jobs."""

from urllib.parse import urlsplit

from flask import current_app, has_request_context, request

from .links import safe_http_url
from .models import NotificationConfig
from .saas import managed_public_url


def _validated_base(value):
    base = safe_http_url(value, max_length=500)
    if base:
        parts = urlsplit(base)
        if parts.username is None and not parts.query and not parts.fragment:
            return base.rstrip('/')
    return ''


def public_base_url(config=None, *, fallback=True, fallback_scheme=None):
    if config is None:
        setting = NotificationConfig.query.filter_by(key='service_base_url').first()
        configured = setting.value if setting else ''
    else:
        configured = config.get('service_base_url')
    for candidate in (managed_public_url(), configured):
        if candidate:
            base = _validated_base(candidate)
            if base:
                return base
            current_app.logger.warning('Ignoring invalid public application URL configuration')
    if fallback:
        if has_request_context():
            return _validated_base(request.url_root.replace(
                f'{request.scheme}://', f'{fallback_scheme or request.scheme}://', 1,
            ))
        server = current_app.config.get('SERVER_NAME')
        if server:
            scheme = fallback_scheme or current_app.config['PREFERRED_URL_SCHEME']
            root = current_app.config['APPLICATION_ROOT']
            return _validated_base(f'{scheme}://{server}{root}')
    return ''


def public_url(endpoint, *, config=None, fallback=True, fallback_scheme=None, anchor=None, **values):
    base = public_base_url(config, fallback=fallback, fallback_scheme=fallback_scheme)
    if not base:
        return ''
    parts = urlsplit(base)
    adapter = current_app.url_map.bind(parts.netloc, script_name=parts.path, url_scheme=parts.scheme)
    url = adapter.build(endpoint, values, force_external=True)
    return f'{url}#{anchor}' if anchor else url
