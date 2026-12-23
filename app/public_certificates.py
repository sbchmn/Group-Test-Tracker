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
import stat
import subprocess
import sys
import tempfile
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
from .models import CertificateDownloadAudit, GroupTest, PublicResult
from .result_attachments import active_attachments
from .storage import (
    MAX_CERTIFICATE_BYTES, StorageConfigurationError, StorageReadError, read_result_file, result_file_is_public,
)


WATERMARK_VERSION = 1
CACHE_BYTES = 512 * 1024 * 1024
CACHE_SECONDS = 3600
VIEWER_CODE_LENGTH = 20
CONTENT_TYPES = {'pdf': 'application/pdf', 'png': 'image/png', 'webp': 'image/webp'}


class CertificateUnavailable(RuntimeError):
    def __init__(self, reason, *, renderer_status=None):
        super().__init__(reason)
        self.reason = reason
        self.renderer_status = renderer_status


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
    return hmac.new(secret, f'public-certificate-viewer:{user_id}'.encode(), hashlib.sha256).hexdigest()[:VIEWER_CODE_LENGTH]


def lookup_watermark_viewers(value, users):
    parts = [part.strip() for part in value.strip().rsplit('|', 2)]
    if len(parts) != 1 and (
        len(parts) != 3 or not parts[0]
        or not re.fullmatch(r'(?:Public\s+Result|Group\s+Test)\s+#\s*[0-9]+', parts[1], re.IGNORECASE)
    ):
        raise ValueError('Enter a viewer code or the full signed-in certificate watermark.')
    code = parts[-1].lower()
    if not re.fullmatch(rf'[0-9a-f]{{{VIEWER_CODE_LENGTH}}}', code):
        raise ValueError('Enter the 20-character viewer code or the full signed-in certificate watermark.')
    return [user for user in users if hmac.compare_digest(_viewer_code(user.id), code)]


def _watermark(result_id, viewer_id, *, result_label='Public Result'):
    name = ' '.join(''.join(char for char in brand_name() if char.isprintable()).split())[:80]
    label = f'{name} | {result_label} #{result_id}'
    code = _viewer_code(viewer_id)
    return f'{label} | {code}' if code else label


def _render(storage_key, mark):
    try:
        payload, _ = read_result_file(storage_key, MAX_CERTIFICATE_BYTES)
    except StorageConfigurationError as exc:
        raise CertificateUnavailable('storage_unconfigured') from exc
    except StorageReadError as exc:
        raise CertificateUnavailable('storage_read_failed') from exc
    try:
        renderer = Path(__file__).with_name('certificate_render.py').resolve()
        renderer_env = {'LANG': 'C.UTF-8'}
        # Buildpack Python installations can require their shared-library search path.
        if 'LD_LIBRARY_PATH' in os.environ:
            renderer_env['LD_LIBRARY_PATH'] = os.environ['LD_LIBRARY_PATH']
        result = subprocess.run(
            [sys.executable, '-I', str(renderer), str(MAX_CERTIFICATE_BYTES)],
            input=json.dumps(mark).encode('ascii') + b'\n' + payload,
            cwd='/', env=renderer_env,
            stdout=subprocess.PIPE, stderr=subprocess.PIPE, timeout=16, check=True,
        )
        extension, _, content = result.stdout.partition(b'\n')
        if not extension.isascii() or extension.decode('ascii') not in CONTENT_TYPES or not content:
            raise CertificateUnavailable('renderer_invalid_output')
        return extension.decode('ascii'), content
    except subprocess.TimeoutExpired as exc:
        raise CertificateUnavailable('renderer_timeout') from exc
    except subprocess.CalledProcessError as exc:
        if exc.returncode < 0:
            reason = 'renderer_terminated'
        elif any(marker in (exc.stderr or b'') for marker in
                 (b'ModuleNotFoundError:', b'ImportError:', b'error while loading shared libraries')):
            reason = 'renderer_dependency_unavailable'
        else:
            reason = 'renderer_failed'
        raise CertificateUnavailable(reason, renderer_status=exc.returncode) from exc
    except OSError as exc:
        raise CertificateUnavailable('renderer_start_failed') from exc


def _cached_render(directory, cache_key, storage_key, mark):
    try:
        directory.mkdir(mode=0o700, parents=True, exist_ok=True)
        directory_info = directory.lstat()
        if (not stat.S_ISDIR(directory_info.st_mode)
                or directory_info.st_uid != os.getuid() or directory_info.st_mode & 0o077):
            raise CertificateUnavailable('cache_not_private')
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
                            raise CertificateUnavailable('renderer_busy')
                        time.sleep(0.05)
                artifact = cache.get(cache_key)
                if artifact is None:
                    artifact = _render(storage_key, mark)
                    try:
                        cache.set(cache_key, artifact, expire=CACHE_SECONDS)
                    except (OSError, sqlite3.Error, Timeout):
                        # The derivative is safe to serve even when the cache cannot save it.
                        current_app.logger.warning('Certificate derivative cache write failed')
                return artifact
    except (OSError, sqlite3.Error, Timeout) as exc:
        raise CertificateUnavailable('cache_unavailable') from exc


def rendered_certificate(result_id, storage_key, viewer_id, *, result_label='Public Result'):
    mark = _watermark(result_id, viewer_id, result_label=result_label)
    version = _source_version(storage_key)
    cache_key = hashlib.sha256(f'{WATERMARK_VERSION}:{version}:{mark}'.encode()).hexdigest()
    configured = current_app.config['CERTIFICATE_CACHE_DIR']
    saved_fallback = current_app.extensions.get('certificate_cache_fallback')
    if not configured and saved_fallback:
        return _cached_render(saved_fallback, cache_key, storage_key, mark)
    directory = Path(configured or Path(current_app.instance_path) / 'certificate-cache')
    try:
        return _cached_render(directory, cache_key, storage_key, mark)
    except CertificateUnavailable as exc:
        if configured or exc.reason not in {'cache_unavailable', 'cache_not_private'}:
            raise
        # Some runtimes mount the application directory read-only. Keep the fallback
        # shared across workers for this instance, with the same ownership checks.
        namespace = hashlib.sha256(os.fsencode(current_app.instance_path)).hexdigest()[:20]
        try:
            fallback = Path(tempfile.gettempdir()) / f'gtm-certificates-{os.getuid()}-{namespace}'
        except OSError as err:
            raise CertificateUnavailable('cache_unavailable') from err
        artifact = _cached_render(fallback, cache_key, storage_key, mark)
        current_app.extensions['certificate_cache_fallback'] = fallback
        current_app.logger.info('Using temporary certificate cache because the default failed (%s)', exc.reason)
        return artifact


def deliver_watermarked(result, storage_key, filename, *, download=False, attachment_id=None):
    viewer_id = current_user.id if current_user.is_authenticated else None
    label = 'Group Test' if isinstance(result, GroupTest) else 'Public Result'
    try:
        extension, payload = rendered_certificate(result.id, storage_key, viewer_id, result_label=label)
    except CertificateUnavailable as exc:
        current_app.logger.warning(
            'Certificate derivative unavailable for %s %s attachment=%s reason=%s renderer_status=%s',
            label, result.id, attachment_id if attachment_id is not None else 'cover', exc.reason, exc.renderer_status,
        )
        return _unavailable(result)
    name = f'{Path(filename).stem}.{extension}'
    response = send_file(io.BytesIO(payload), mimetype=CONTENT_TYPES[extension],
                         download_name=name, as_attachment=download, etag=False)
    response.headers['Accept-Ranges'] = 'bytes'
    return private_response(response)


def _unavailable(result):
    response = private_response((render_template(
        'public_certificate_unavailable.html', result=result, group_test=isinstance(result, GroupTest),
    ), 503))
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
        owner = {'group_test_id' if isinstance(result, GroupTest) else 'public_result_id': result.id}
        db.session.add(CertificateDownloadAudit(
            admin_id=current_user.id, attachment_id=attachment_id, source_version=_source_version(storage_key),
            **owner,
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
@click.option('--result-id', type=click.IntRange(min=1), help='Check one published Public Result.')
@with_appcontext
def check_public_certificates(result_id):
    """Check origin privacy and warm guest watermarks for published certificates."""
    failed = checked = 0
    results = PublicResult.query.filter_by(publication_status='published')
    if result_id is not None:
        results = results.filter_by(id=result_id)
        if not results.first():
            raise click.ClickException(f'Published Public Result #{result_id} was not found.')
    for result in results.yield_per(50):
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
            except CertificateUnavailable as exc:
                click.echo(f'Watermark failed for Public Result #{result.id} ({exc.reason}, '
                           f'renderer status {exc.renderer_status}).', err=True)
                failed += 1
            except (StorageConfigurationError, StorageReadError):
                click.echo(f'Origin check failed for Public Result #{result.id}.', err=True)
                failed += 1
    click.echo(f'Checked {checked} certificates. {failed} failed.')
    if failed:
        raise click.ClickException('Resolve certificate readiness failures before rollout.')
