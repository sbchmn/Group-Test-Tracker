"""Application delivery of private originals and viewer-specific derivatives."""

import fcntl
import hashlib
import hmac
import io
import json
import os
from pathlib import Path
import re
import sqlite3
import subprocess
import sys
import time
from urllib.parse import parse_qsl

import click
from diskcache import Cache, Timeout
from flask import current_app, make_response, render_template, request, send_file
from flask.cli import with_appcontext
from flask_login import current_user

from . import db, limiter
from .abuse_protection import rate_identity
from .branding import brand_name
from .models import CertificateDownloadAudit, PublicResult
from .result_attachments import active_attachments
from .storage import (
    MAX_CERTIFICATE_BYTES, StorageConfigurationError, StorageReadError, read_result_file, result_file_is_public,
)


WATERMARK_VERSION = 1
CACHE_BYTES = 512 * 1024 * 1024
CACHE_SECONDS = 3600
CONTENT_TYPES = {'pdf': 'application/pdf', 'png': 'image/png', 'webp': 'image/webp'}


class CertificateUnavailable(RuntimeError):
    pass


certificate_limit = limiter.shared_limit(
    lambda: current_app.config['PUBLIC_CERTIFICATE_RATE_LIMIT'],
    scope='public-certificates', key_func=rate_identity,
)
public_results_limit = limiter.shared_limit(
    lambda: current_app.config['PUBLIC_RESULTS_RATE_LIMIT'],
    scope='public-result-browsing', key_func=rate_identity,
)


def private_response(response):
    response = make_response(response)
    response.headers['Cache-Control'] = 'private, no-store'
    response.vary.add('Cookie')
    return response


def _source_version(storage_key):
    # Uploads use a new object key for each version. No derivative is addressable by its cache key.
    return hashlib.sha256(storage_key.encode()).hexdigest()


def _viewer_code(user_id):
    if user_id is None:
        return None
    secret = current_app.secret_key
    if isinstance(secret, str):
        secret = secret.encode()
    return hmac.new(secret, f'public-certificate-viewer:{user_id}'.encode(), hashlib.sha256).hexdigest()[:20]


def _watermark(result_id, viewer_id):
    name = ' '.join(''.join(char for char in brand_name() if char.isprintable()).split())[:80]
    label = f'{name} | Public Result #{result_id}'
    code = _viewer_code(viewer_id)
    return f'{label} | {code}' if code else label


def _render(storage_key, mark):
    try:
        payload, _ = read_result_file(storage_key, MAX_CERTIFICATE_BYTES)
        renderer = Path(__file__).with_name('certificate_render.py').resolve()
        result = subprocess.run(
            [sys.executable, '-I', str(renderer), str(MAX_CERTIFICATE_BYTES)],
            input=json.dumps(mark).encode('ascii') + b'\n' + payload,
            cwd='/', env={'LANG': 'C.UTF-8'},
            stdout=subprocess.PIPE, stderr=subprocess.DEVNULL, timeout=16, check=True,
        )
        extension, _, content = result.stdout.partition(b'\n')
        extension = extension.decode('ascii')
        if extension not in CONTENT_TYPES or not content:
            raise CertificateUnavailable('Invalid render output.')
        return extension, content
    except (StorageConfigurationError, StorageReadError, OSError, subprocess.SubprocessError) as exc:
        raise CertificateUnavailable('The certificate could not be rendered.') from exc


def rendered_certificate(result_id, storage_key, viewer_id):
    mark = _watermark(result_id, viewer_id)
    version = _source_version(storage_key)
    cache_key = hashlib.sha256(f'{WATERMARK_VERSION}:{version}:{mark}'.encode()).hexdigest()
    directory = Path(current_app.config['CERTIFICATE_CACHE_DIR'] or Path(current_app.instance_path) / 'certificate-cache')
    try:
        directory.mkdir(mode=0o700, parents=True, exist_ok=True)
        if directory.stat().st_uid != os.getuid() or directory.stat().st_mode & 0o077:
            raise CertificateUnavailable('The certificate cache requires a private directory.')
        with Cache(str(directory), size_limit=CACHE_BYTES, timeout=2) as cache:
            artifact = cache.get(cache_key)
            if artifact is not None:
                return artifact
            # Two locks bound concurrent rendering across web workers on the same filesystem.
            lane = int(cache_key[0], 16) % 2
            with (directory / f'render-{lane}.lock').open('a') as lock:
                deadline = time.monotonic() + 4
                while True:
                    try:
                        fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
                        break
                    except BlockingIOError:
                        if time.monotonic() >= deadline:
                            raise CertificateUnavailable('Certificate renderer busy.')
                        time.sleep(0.05)
                artifact = cache.get(cache_key)
                if artifact is None:
                    artifact = _render(storage_key, mark)
                    cache.set(cache_key, artifact, expire=CACHE_SECONDS)
                return artifact
    except (OSError, sqlite3.Error, Timeout) as exc:
        raise CertificateUnavailable('The certificate cache is unavailable.') from exc


def deliver_watermarked(result, storage_key, filename, *, download=False):
    viewer_id = current_user.id if current_user.is_authenticated else None
    try:
        extension, payload = rendered_certificate(result.id, storage_key, viewer_id)
    except CertificateUnavailable:
        current_app.logger.warning('Certificate derivative unavailable for Public Result %s', result.id)
        return _unavailable(result)
    name = f'{Path(filename).stem}.{extension}'
    response = send_file(io.BytesIO(payload), mimetype=CONTENT_TYPES[extension],
                         download_name=name, as_attachment=download, etag=False)
    response.headers['Accept-Ranges'] = 'bytes'
    return private_response(response)


def _unavailable(result):
    response = private_response((render_template('public_certificate_unavailable.html', result=result), 503))
    response.headers['Retry-After'] = '5'
    return response


def deliver_original(result, storage_key, filename, attachment_id):
    try:
        payload, _ = read_result_file(storage_key, MAX_CERTIFICATE_BYTES)
    except (StorageConfigurationError, StorageReadError):
        return _unavailable(result)
    response = send_file(io.BytesIO(payload), mimetype='application/octet-stream',
                         download_name=filename, as_attachment=True, etag=False)
    if request.method == 'GET':
        db.session.add(CertificateDownloadAudit(
            admin_id=current_user.id, public_result_id=result.id, attachment_id=attachment_id,
            source_version=_source_version(storage_key),
        ))
        db.session.commit()
    return private_response(response)


# Only resume the exact file routes that can start the verification flow.
_CERTIFICATE_PATH = re.compile(
    r'/result-image/public/[0-9]+|/result-attachments/[0-9]+'
    r'|/admin/public-results/[0-9]+/certificate-original(?:/[0-9]+)?'
)


def certificate_return_path(value):
    path, separator, query = (value or '').partition('?')
    if not _CERTIFICATE_PATH.fullmatch(path):
        return None
    path = request.script_root + path
    if not separator or not query:
        return path
    # Canonicalize to the only supported certificate query option.
    return path + '?download=1' if ('download', '1') in parse_qsl(query) else path


@click.command('check-public-certificates')
@with_appcontext
def check_public_certificates():
    """Check origin privacy and warm guest watermarks for published certificates."""
    failed = checked = 0
    for result in PublicResult.query.filter_by(publication_status='published').yield_per(50):
        keys = {item.storage_key for item in active_attachments(result)}
        if result.results_image_key:
            keys.add(result.results_image_key)
        for key in keys:
            checked += 1
            try:
                rendered_certificate(result.id, key, None)
                if result_file_is_public(key):
                    click.echo(f'Original is publicly readable for Public Result #{result.id}.', err=True)
                    failed += 1
            except (CertificateUnavailable, StorageConfigurationError, StorageReadError):
                click.echo(f'Certificate readiness check failed for Public Result #{result.id}.', err=True)
                failed += 1
    click.echo(f'Checked {checked} certificates. {failed} failed.')
    if failed:
        raise click.ClickException('Resolve certificate readiness failures before rollout.')
