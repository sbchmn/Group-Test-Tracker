from concurrent.futures import ThreadPoolExecutor
from datetime import datetime, timedelta
import io
import json
import os
import re
import subprocess
from unittest.mock import Mock
from urllib.parse import parse_qs
from uuid import uuid4

import pymupdf
import pytest
from PIL import Image
from werkzeug.datastructures import FileStorage

from app import create_app, db
from app.models import (
    CertificateAccessGrant, CertificateDownloadAudit, GroupTest, NotificationConfig, Participation, PublicResult, User,
)
from app.public_certificates import _viewer_code
from app.result_analysis.service import enqueue_analysis
from app.result_analysis.settings import get_analysis_settings
from app.result_analysis.sources import acquire_run_source
from app.result_analysis.types import ProviderCapabilities
from app.result_attachments import add_attachment, remove_attachment
from app.storage import upload_result_image


@pytest.fixture
def certificate_site(tmp_path, monkeypatch):
    config = {
        'TESTING': True, 'SECRET_KEY': 'certificate-integration-secret',
        'SQLALCHEMY_DATABASE_URI': f'sqlite:///{tmp_path / "site.db"}',
        'WTF_CSRF_ENABLED': False, 'TRUSTED_PROXY_HOPS': 0,
        'TURNSTILE_ENABLED': True, 'TURNSTILE_SITE_KEY': 'widget-key',
        'TURNSTILE_SECRET_KEY': 'test-secret', 'TURNSTILE_HOSTNAME': 'localhost',
        'CERTIFICATE_CACHE_DIR': str(tmp_path / 'private-certificate-cache'),
    }
    app = create_app(config)
    with app.app_context():
        db.create_all()
        users = []
        for name in ('admin', 'member-one', 'member-two'):
            user = User(username=name, email=f'{name}@example.net', is_admin=name == 'admin')
            user.set_password('test-password')
            db.session.add(user)
            users.append(user)
        db.session.flush()
        first = PublicResult(title='Public report', created_by=users[0].id, results_image_key='legacy.pdf')
        other = PublicResult(title='Other public report', created_by=users[0].id)
        db.session.add_all([first, other])
        db.session.flush()
        attachment = add_attachment(first, 'named.png', 'Lab image.png', users[0].id)
        db.session.add_all(NotificationConfig(key=key, value=value) for key, value in (
            ('public_results_allow_anonymous', 'true'),
            ('result_analysis_openai_enabled', 'true'),
            ('result_analysis_openai_api_key', 'fixture'),
        ))
        db.session.commit()
        ids = (first.id, other.id, attachment.id)

    with pymupdf.open() as document:
        document.new_page().insert_text((40, 40), 'Mass 16 mg')
        document.new_page().insert_text((40, 40), 'Purity 99.4%')
        pdf = document.tobytes()
    image = io.BytesIO()
    Image.new('RGB', (640, 480), 'white').save(image, 'PNG')
    objects = {'legacy.pdf': (pdf, 'application/pdf'), 'named.png': (image.getvalue(), 'image/png')}
    read = Mock(side_effect=lambda key, max_bytes: objects[key])
    monkeypatch.setattr('app.public_certificates.read_result_file', read)

    def verify(request, timeout):
        fields = parse_qs(request.data.decode())
        assert fields['secret'] == ['test-secret']
        assert timeout <= 5
        action = fields['response'][0]
        return io.BytesIO(json.dumps({'success': True, 'action': action, 'hostname': 'localhost'}).encode())

    monkeypatch.setattr('app.abuse_protection.urlopen', verify)
    return app, config, ids, objects, read


def _login(client, name):
    response = client.post('/login', data={
        'username': name, 'password': 'test-password', 'cf-turnstile-response': 'login',
    })
    assert response.status_code == 302


def _grant(client, file_url):
    blocked = client.get(file_url)
    assert blocked.status_code == 302 and '/public-results/verify?' in blocked.location
    assert blocked.headers['Cache-Control'] == 'private, no-store'
    assert client.post(blocked.location, data={'cf-turnstile-response': 'certificate'}).status_code == 303


def test_admin_can_look_up_inactive_viewer_by_code_or_full_watermark(certificate_site):
    from app.public_certificates import _viewer_code, _watermark

    app, _, (result_id, _, _), _, _ = certificate_site
    with app.app_context():
        viewer = User.query.filter_by(username='member-one').one()
        viewer.is_active = False
        db.session.commit()
        viewer_id = viewer.id
        code = _viewer_code(viewer_id).upper()
        watermark = _watermark(result_id, viewer_id).replace(' | ', ' |\n')
        guest_watermark = _watermark(result_id, None)

    client = app.test_client()
    _login(client, 'admin')
    page = client.get('/admin/users').get_data(as_text=True)
    assert 'Certificate watermark lookup' in page
    assert code.lower() not in page
    for value in (f' {code} ', watermark, watermark.replace('Public Result', 'Group Test')):
        response = client.post('/admin/users', data={'watermark': value})
        assert response.headers['Cache-Control'] == 'private, no-store'
        body = response.get_data(as_text=True)
        result = body.split('aria-label="Matching accounts"', 1)[1].split('</ul>', 1)[0]
        assert f'/admin/users/{viewer_id}/edit' in result
        assert f'User ID {viewer_id} · Inactive' in result
        assert 'member-two' not in result

    unknown = client.post('/admin/users', data={'watermark': '0' * 20})
    assert 'No account matches this code' in unknown.get_data(as_text=True)
    guest = client.post('/admin/users', data={'watermark': guest_watermark})
    assert 'watermark-lookup-error' in guest.get_data(as_text=True)


def test_viewer_lookup_requires_admin_and_csrf(certificate_site):
    app, *_ = certificate_site
    guest = app.test_client()
    assert '/login' in guest.post('/admin/users', data={'watermark': '0' * 20}).location
    member = app.test_client()
    _login(member, 'member-one')
    assert '/dashboard' in member.post('/admin/users', data={'watermark': '0' * 20}).location
    admin = app.test_client()
    _login(admin, 'admin')
    app.config['WTF_CSRF_ENABLED'] = True
    assert admin.post('/admin/users', data={'watermark': '0' * 20}).status_code == 400
    page = admin.get('/admin/users').get_data(as_text=True)
    token = re.search(r'name="csrf_token" value="([^"]+)"', page).group(1)
    assert admin.post('/admin/users', data={'watermark': '0' * 20, 'csrf_token': token}).status_code == 200


def test_account_forms_verify_before_side_effects(certificate_site, monkeypatch):
    app, *_ = certificate_site
    welcome, reset = Mock(), Mock()
    monkeypatch.setattr('app.routes.send_notification_message', welcome)
    monkeypatch.setattr('app.routes._send_account_reset_link', reset)
    client = app.test_client()
    signup = {'username': 'new-user', 'email': 'new@example.net', 'password': 'test-password',
              'confirm_password': 'test-password', 'notification_channel': 'email'}
    assert 'data-action="signup"' in client.post('/register', data=signup).get_data(as_text=True)
    assert not welcome.called
    assert client.post('/register', data=dict(signup, **{'cf-turnstile-response': 'signup'})).status_code == 302
    welcome.assert_called_once()
    login = {'username': 'member-one', 'password': 'test-password'}
    assert client.post('/login', data=dict(login, **{'cf-turnstile-response': 'signup'})).status_code == 200
    with client.session_transaction() as session:
        assert '_user_id' not in session
    assert client.post('/password-reset', data={'username': 'member-one'}).status_code == 200
    assert not reset.called
    for name in ('member-one', 'unknown-user'):
        response = client.post('/password-reset', follow_redirects=True,
                               data={'username': name, 'cf-turnstile-response': 'password_reset'})
        assert 'If an account matches' in response.get_data(as_text=True)
    reset.assert_called_once()

    def unavailable(*args, **kwargs):
        raise TimeoutError

    monkeypatch.setattr('app.abuse_protection.urlopen', unavailable)
    response = client.post('/login', data=dict(login, **{'cf-turnstile-response': 'login'}))
    assert 'Verification is temporarily unavailable' in response.get_data(as_text=True)
    with client.session_transaction() as session:
        assert '_user_id' not in session


def test_admin_turnstile_settings_apply_without_restart_and_keep_secret_private(certificate_site, monkeypatch):
    app, _, _, _, _ = certificate_site
    admin = app.test_client()
    _login(admin, 'admin')
    url = '/admin/settings/turnstile'
    page = admin.get(url).get_data(as_text=True)
    assert 'widget-key' in page
    assert 'test-secret' not in page
    assert app.test_client().get(url).status_code == 302

    data = {'site_key': 'new-site-key', 'secret_key': 'new-private-secret', 'hostname': 'localhost'}
    assert admin.post(url, data=data).status_code == 302
    assert 'cf-turnstile' not in app.test_client().get('/login').get_data(as_text=True)
    with app.app_context():
        stored = NotificationConfig.query.filter_by(key='turnstile_widget_settings').one()
        assert 'new-private-secret' not in stored.value
        assert json.loads(stored.value)['secret']

    data.update(enabled='y', secret_key='')
    assert admin.post(url, data=data).status_code == 302
    page = app.test_client().get('/login').get_data(as_text=True)
    assert 'data-sitekey="new-site-key"' in page
    assert 'new-private-secret' not in page

    def verify(request, timeout):
        assert parse_qs(request.data.decode())['secret'] == ['new-private-secret']
        return io.BytesIO(b'{"success":true,"action":"login","hostname":"localhost"}')

    monkeypatch.setattr('app.abuse_protection.urlopen', verify)
    _login(app.test_client(), 'member-one')
    app.config['TURNSTILE_FORCE_DISABLED'] = True
    assert 'cf-turnstile' not in app.test_client().get('/login').get_data(as_text=True)
    assert 'forced off' in admin.get(url).get_data(as_text=True)


def test_admin_validation_keeps_existing_turnstile_settings(certificate_site):
    app, *_ = certificate_site
    admin = app.test_client()
    _login(admin, 'admin')
    url = '/admin/settings/turnstile'
    page = admin.post(url, data={'enabled': 'y', 'site_key': 'candidate', 'hostname': 'https://example.net'})
    assert 'Enter a hostname' in page.get_data(as_text=True)
    assert 'data-sitekey="widget-key"' in app.test_client().get('/login').get_data(as_text=True)
    member = app.test_client()
    _login(member, 'member-one')
    assert member.post(url, data={'site_key': 'candidate'}).location.endswith('/dashboard')
    app.config['RATELIMIT_ENABLED'] = True
    unavailable = admin.post(url, data={'enabled': 'y', 'site_key': 'candidate', 'hostname': 'localhost'})
    assert 'Configure shared rate limiting before enabling' in unavailable.get_data(as_text=True)


def test_tag_page_respects_certificate_grants_and_original_access(certificate_site):
    from app.models import Tag

    app, _, (result_id, _, file_id), _, storage = certificate_site
    with app.app_context():
        tag = Tag(name='Shed GB#3', normalized_name='shed gb#3')
        result = db.session.get(PublicResult, result_id)
        result.tags.append(tag)
        db.session.commit()
        url = f'/public-results/tag/{tag.id}'

    client = app.test_client()
    page = client.get(url)
    assert page.status_code == 200
    assert page.headers['Cache-Control'] == 'private, no-store'
    assert 'Cookie' in page.vary
    assert 'Preview certificate' not in page.text and '<iframe' not in page.text
    assert 'Download original' not in page.text
    assert not storage.called
    _grant(client, f'/result-attachments/{file_id}')
    granted = client.get(url).text
    assert 'Preview certificate' in granted
    assert f'<iframe src="/result-image/public/{result_id}"' in granted
    assert 'Download original' not in granted
    _login(client, 'admin')
    admin = client.get(url).text
    assert 'Preview certificate' not in admin
    assert admin.count('Download original') == 2


def test_certificate_grants_expire_and_are_revoked_on_identity_change(certificate_site):
    app, _, (result, _, file_id), _, storage = certificate_site
    cover = f'/result-image/public/{result}'
    download = f'/result-attachments/{file_id}?download=1'
    client = app.test_client()
    assert client.get('/public-results/verify?next=//example.net').status_code == 400
    assert client.head(cover).status_code == 302
    blocked = client.get(download)
    assert client.post(blocked.location, data={'cf-turnstile-response': 'login'}).status_code == 200
    assert not storage.called
    assert client.post(blocked.location, data={'cf-turnstile-response': 'certificate'}).location == download
    assert client.get(download).status_code == 200
    assert client.get(cover, headers={'Range': 'bytes=0-10'}).status_code == 206

    _login(client, 'member-one')
    _grant(client, cover)
    cookie = client.get_cookie('session').value
    assert client.get('/logout').status_code == 302
    # A session cookie copied before logout cannot recover the revoked certificate grant.
    replay = app.test_client()
    replay.set_cookie('session', cookie)
    assert '/public-results/verify?' in replay.get(cover).location

    _grant(client, cover)
    with app.app_context():
        CertificateAccessGrant.query.update({'expires_at': datetime.utcnow() - timedelta(seconds=1)})
        db.session.commit()
    assert '/public-results/verify?' in client.get(cover).location


def test_rendering_is_viewer_specific_and_private_for_concurrent_pdf_reads(certificate_site):
    app, _, (result, _, file_id), objects, storage = certificate_site
    cover = f'/result-image/public/{result}'
    clients = [app.test_client() for _ in range(3)]
    for client, name in zip(clients[1:], ('member-one', 'member-two'), strict=True):
        _login(client, name)
    for client in clients:
        _grant(client, cover)
    with ThreadPoolExecutor(max_workers=3) as workers:
        responses = list(workers.map(lambda client: client.get(cover), clients))
    # If two different variants contend for the same renderer, the request can safely be retried.
    responses = [client.get(cover) if response.status_code == 503 else response
                 for client, response in zip(clients, responses, strict=True)]
    codes = []
    for position, response in enumerate(responses):
        assert response.status_code == 200
        assert response.headers['Cache-Control'] == 'private, no-store'
        assert 'Location' not in response.headers
        assert response.data != objects['legacy.pdf'][0]
        with pymupdf.open(stream=response.data, filetype='pdf') as document:
            assert len(document) == 2
            pages = [page.get_text() for page in document]
            assert 'Mass 16 mg' in pages[0] and 'Purity 99.4%' in pages[1]
            assert all(page.count(f'Public Result #{result}') > 2 for page in pages)
            page_codes = [set(re.findall(r'\b[0-9a-f]{20}\b', page)) for page in pages]
            assert page_codes[0] == page_codes[1]
            assert len(page_codes[0]) == int(position > 0)
            codes.extend(page_codes[0])
    assert len(set(codes)) == 2
    assert storage.call_count == 3
    assert clients[1].get(cover).data == responses[1].data
    assert storage.call_count == 3

    filename = clients[2].get(f'/result-attachments/{file_id}?download=1')
    assert filename.status_code == 200 and 'attachment;' in filename.headers['Content-Disposition']
    with Image.open(io.BytesIO(filename.data)) as marked:
        assert marked.size == (640, 480)
        assert marked.getpixel((0, 0)) == (255, 255, 255, 255)
        assert any(low < 255 for low, _ in marked.getextrema()[:3])


def test_admin_originals_keep_exact_bytes_and_audit_access(certificate_site, monkeypatch):
    app, _, (result, other, file_id), objects, _ = certificate_site
    legacy = f'/admin/public-results/{result}/certificate-original'
    named = f'{legacy}/{file_id}'
    member = app.test_client()
    _login(member, 'member-one')
    assert member.get(named).status_code == 403
    admin = app.test_client()
    _login(admin, 'admin')
    for path in (f'/public-results/{result}', f'/admin/public-results/{result}/edit'):
        page = admin.get(path).get_data(as_text=True)
        assert 'Download original' in page
        assert legacy in page and named in page
    _grant(admin, legacy)
    for path, key in ((legacy, 'legacy.pdf'), (named, 'named.png')):
        response = admin.get(path)
        assert response.status_code == 200
        assert response.headers['Cache-Control'] == 'private, no-store'
        assert response.data == objects[key][0]
    assert admin.get(f'/admin/public-results/{other}/certificate-original/{file_id}').status_code == 404
    with app.app_context():
        audits = CertificateDownloadAudit.query.order_by(CertificateDownloadAudit.id).all()
        assert [row.attachment_id for row in audits] == [None, file_id]
        assert all(row.admin_id == User.query.filter_by(username='admin').one().id for row in audits)
        target = db.session.get(PublicResult, result)
        run = enqueue_analysis(target, 'upload')
        assert run.source_reference == 'legacy.pdf'
        monkeypatch.setattr('app.result_analysis.sources.read_result_file', lambda key, limit: objects[key])
        document = acquire_run_source(run, ProviderCapabilities(direct_pdf=True, image_media_types=()),
                                      get_analysis_settings())
        assert document.raw_bytes == objects['legacy.pdf'][0]
        remove_attachment(target.result_attachments[0])
        target.publication_status = 'unpublished'
        db.session.commit()
    assert admin.get(named).status_code == 404
    assert member.get(f'/result-image/public/{result}').status_code == 404


def test_replacement_bypasses_cached_version_and_failure_never_sends_original(certificate_site, monkeypatch, caplog):
    app, _, (result, _, _), objects, storage = certificate_site
    cover = f'/result-image/public/{result}'
    client = app.test_client()
    _grant(client, cover)
    assert client.get(cover).status_code == 200
    with app.app_context():
        target = db.session.get(PublicResult, result)
        target.results_image_key = 'replacement.pdf'
        db.session.commit()
    objects['replacement.pdf'] = (b'%PDF-invalid', 'application/pdf')
    sign = Mock()
    monkeypatch.setattr('app.routes.generate_result_image_presigned_url', sign)
    response = client.get(cover)
    assert response.status_code == 503
    assert 'Try again' in response.get_data(as_text=True)
    assert 'Location' not in response.headers
    assert response.headers['Cache-Control'] == 'private, no-store'
    assert storage.call_args.args[0] == 'replacement.pdf'
    assert not sign.called
    assert 'reason=renderer_failed renderer_status=1' in caplog.text


def test_unwritable_default_cache_uses_private_temporary_directory(certificate_site, monkeypatch, tmp_path):
    app, _, (result, _, _), _, storage = certificate_site
    instance = tmp_path / 'read-only-instance'
    instance.write_bytes(b'')
    monkeypatch.setattr(app, 'instance_path', str(instance))
    monkeypatch.setattr('app.public_certificates.tempfile.gettempdir', lambda: str(tmp_path))
    app.config['CERTIFICATE_CACHE_DIR'] = ''
    client = app.test_client()
    cover = f'/result-image/public/{result}'
    _grant(client, cover)
    response = client.get(cover)
    assert response.status_code == 200
    fallback, = tmp_path.glob('gtm-certificates-*')
    assert fallback.stat().st_mode & 0o777 == 0o700
    assert client.get(cover).data == response.data
    storage.assert_called_once()


def test_explicit_nonprivate_cache_is_reported(certificate_site, tmp_path, caplog):
    app, _, (result, _, file_id), _, storage = certificate_site
    directory = tmp_path / 'nonprivate'
    directory.mkdir()
    directory.chmod(0o755)
    app.config['CERTIFICATE_CACHE_DIR'] = str(directory)
    client = app.test_client()
    path = f'/result-attachments/{file_id}'
    _grant(client, path)
    assert client.get(path).status_code == 503
    assert f'Public Result {result} attachment={file_id} reason=cache_not_private' in caplog.text
    storage.assert_not_called()


def test_renderer_dependency_error_is_logged_without_stderr(certificate_site, monkeypatch, caplog):
    app, _, (_, _, file_id), _, _ = certificate_site
    error_text = b'ImportError: internal deployment pathname'
    run = Mock(side_effect=subprocess.CalledProcessError(1, 'renderer', stderr=error_text))
    monkeypatch.setattr('app.public_certificates.subprocess.run', run)
    monkeypatch.setenv('LD_LIBRARY_PATH', '/opt/runtime')
    client = app.test_client()
    path = f'/result-attachments/{file_id}'
    _grant(client, path)
    assert client.get(path).status_code == 503
    assert 'reason=renderer_dependency_unavailable renderer_status=1' in caplog.text
    assert error_text.decode() not in caplog.text
    assert run.call_args.kwargs['env']['LD_LIBRARY_PATH'] == '/opt/runtime'


def test_public_storage_opt_out_is_explicit_and_admin_only(certificate_site, monkeypatch):
    app, _, (result, _, _), objects, _ = certificate_site
    client = app.test_client()
    _login(client, 'admin')
    sign = Mock(return_value='https://storage.example/signed')
    monkeypatch.setattr('app.routes.generate_result_image_presigned_url', sign)
    storage_client = Mock()
    monkeypatch.setattr('app.storage._build_client', Mock(return_value=storage_client))
    with app.app_context():
        db.session.add_all(NotificationConfig(key=key, value=value) for key, value in (
            ('storage_enabled', 'true'), ('storage_bucket', 'fixture'),
            ('storage_access_key_id', 'fixture'), ('storage_secret_access_key', 'fixture'),
            ('storage_make_public', 'true'),
        ))
        db.session.commit()

    def uploaded(category):
        with app.app_context():
            upload_result_image(FileStorage(io.BytesIO(objects['named.png'][0]), filename='report.png'), category)
        return storage_client.put_object.call_args.kwargs

    assert 'ACL' not in uploaded('public-results')
    assert 'ACL' not in uploaded('group-tests')
    member = app.test_client()
    _login(member, 'member-one')
    settings = '/admin/public-results/access'
    assert member.post(settings, data={'certificate_protection': 'disabled'}).location.endswith('/dashboard')
    assert 'ACL' not in uploaded('public-results')
    assert client.post(settings, data={'certificate_protection': 'disabled', 'allow_anonymous': 'y'}).status_code == 302
    assert uploaded('public-results')['ACL'] == 'public-read'
    assert 'ACL' not in uploaded('group-tests')
    assert app.test_client().get(f'/result-image/public/{result}').location == sign.return_value
    assert client.post(settings, data={'certificate_protection': 'enabled', 'allow_anonymous': 'y'}).status_code == 302
    assert 'ACL' not in uploaded('public-results')
    assert '/public-results/verify?' in app.test_client().get(f'/result-image/public/{result}').location


def test_redis_limiter_and_grant_apply_across_app_instances(certificate_site):
    uri = os.environ.get('TEST_CERTIFICATE_REDIS_URI')
    if not uri:
        pytest.skip('Set TEST_CERTIFICATE_REDIS_URI to a disposable Redis instance.')
    _, config, (result, _, file_id), _, _ = certificate_site
    settings = dict(config, RATELIMIT_ENABLED=True, RATELIMIT_STORAGE_URI=uri,
                    RATELIMIT_KEY_PREFIX=f'test:{uuid4()}', PUBLIC_CERTIFICATE_RATE_LIMIT='2 per minute',
                    PUBLIC_RESULTS_RATE_LIMIT='1 per minute')
    first, second = [create_app(settings).test_client() for _ in range(2)]
    cover = f'/result-image/public/{result}'
    _grant(first, cover)
    second.set_cookie('session', first.get_cookie('session').value)
    assert second.get(f'/result-attachments/{file_id}').status_code == 200
    response = first.get(cover, headers={'X-Forwarded-For': '198.51.100.9'})
    assert response.status_code == 429
    assert response.headers.get('Retry-After')
    _login(first, 'member-one')
    assert first.get('/my-results').status_code == 200
    second.set_cookie('session', first.get_cookie('session').value)
    assert second.get(f'/public-results/{result}').status_code == 429


def test_database_limiter_applies_across_app_instances_without_redis(certificate_site):
    _, config, (result, _, file_id), _, _ = certificate_site
    settings = dict(config, RATELIMIT_ENABLED=True, RATELIMIT_STORAGE_URI='gtm-db://',
                    PUBLIC_CERTIFICATE_RATE_LIMIT='2 per minute')
    first, second = [create_app(settings).test_client() for _ in range(2)]
    cover = f'/result-image/public/{result}'
    _grant(first, cover)
    second.set_cookie('session', first.get_cookie('session').value)
    assert second.get(f'/result-attachments/{file_id}').status_code == 200
    assert first.get(cover).status_code == 429


def test_preflight_flags_an_original_readable_without_credentials(certificate_site, monkeypatch):
    app, _, (result, _, _), _, _ = certificate_site
    monkeypatch.setattr('app.public_certificates.rendered_certificate', lambda *args: ('pdf', b'derivative'))
    monkeypatch.setattr('app.public_certificates.result_file_is_public', lambda key: key == 'legacy.pdf')
    report = app.test_cli_runner().invoke(args=['check-public-certificates', '--result-id', str(result)])
    assert report.exit_code == 1
    assert f'Original is publicly readable for Public Result #{result}' in report.output
    assert 'Checked 2 certificates. 1 failed.' in report.output


def test_group_test_certificates_watermark_for_paid_viewers_and_keep_admin_original(certificate_site):
    app, _, (_, _, public_attachment_id), objects, read = certificate_site
    original = objects['legacy.pdf']
    objects.update({'group-cover.pdf': original, 'group-named.pdf': original})
    with app.app_context():
        admin = User.query.filter_by(username='admin').one()
        member = User.query.filter_by(username='member-one').one()
        other = User.query.filter_by(username='member-two').one()
        test = GroupTest(title='Private Group Test', status='closed', created_by=admin.id,
                         results_image_key='group-cover.pdf')
        db.session.add(test)
        db.session.flush()
        attachment = add_attachment(test, 'group-named.pdf', 'Lab report.pdf', admin.id)
        db.session.add_all([
            Participation(group_test_id=test.id, user_id=member.id, approved=True, paid_lab=True),
            Participation(group_test_id=test.id, user_id=other.id, approved=True, paid_lab=False),
            NotificationConfig(key='public_results_certificate_protection', value='disabled'),
        ])
        db.session.commit()
        test_id, attachment_id, admin_id, other_id = test.id, attachment.id, admin.id, other.id
        member_code, other_code = _viewer_code(member.id), _viewer_code(other_id)

    cover = f'/result-image/group-test/{test_id}'
    named = f'/result-attachments/{attachment_id}'
    original_url = f'/admin/group-tests/{test_id}/certificate-original'
    named_original = f'{original_url}/{attachment_id}'
    detail = f'/test/{test_id}/results'
    guest, member_client, unpaid, admin_client = [app.test_client() for _ in range(4)]
    _login(member_client, 'member-one')
    _login(unpaid, 'member-two')
    _login(admin_client, 'admin')

    for certificate in (cover, named):
        assert '/login' in guest.get(certificate).location
        assert unpaid.get(certificate).status_code == 403
    for client in (guest, unpaid, member_client):
        for path in (original_url, named_original):
            assert client.get(path).status_code == 403
    read.assert_not_called()

    page = member_client.get(detail).get_data(as_text=True)
    assert f'<iframe src="{cover}"' in page
    assert f'src="{named}"' in page
    assert 'Download original' not in page
    for path in (detail, f'/admin/edit-test/{test_id}', f'/test/{test_id}'):
        admin_page = admin_client.get(path).get_data(as_text=True)
        assert named_original in admin_page
        if path != f'/test/{test_id}':
            assert f'href="{original_url}"' in admin_page

    first_view = {}
    for certificate in (cover, named):
        for suffix in ('', '?download=1'):
            response = member_client.get(certificate + suffix)
            assert response.status_code == 200
            assert response.headers['Cache-Control'] == 'private, no-store'
            assert response.data != original[0]
            with pymupdf.open(stream=response.data, filetype='pdf') as doc:
                assert all(f'Group Test #{test_id} | {member_code}' in page.get_text() for page in doc)
            first_view[certificate] = response.data
        ranged = member_client.get(certificate, headers={'Range': 'bytes=0-9'})
        assert ranged.status_code == 206
        assert ranged.data == first_view[certificate][:10]

    with app.app_context():
        membership = Participation.query.filter_by(group_test_id=test_id, user_id=other_id).one()
        membership.paid_lab = True
        db.session.commit()
    second_view = unpaid.get(named)
    assert second_view.status_code == 200
    assert second_view.data != first_view[named]
    with pymupdf.open(stream=second_view.data, filetype='pdf') as doc:
        assert all(other_code in page.get_text() and member_code not in page.get_text() for page in doc)

    assert admin_client.get(f'{original_url}/{public_attachment_id}').status_code == 404
    for path in (original_url, named_original):
        response = admin_client.get(path)
        assert response.status_code == 200
        assert response.headers['Cache-Control'] == 'private, no-store'
        assert response.data == original[0]
    with app.app_context():
        audits = CertificateDownloadAudit.query.order_by(CertificateDownloadAudit.id).all()
        assert [audit.attachment_id for audit in audits] == [None, attachment_id]
        assert all(audit.admin_id == admin_id and audit.group_test_id == test_id
                   and audit.public_result_id is None for audit in audits)
        remove_attachment(db.session.get(GroupTest, test_id).result_attachments[0])
        db.session.commit()
    assert admin_client.get(named_original).status_code == 404
    assert unpaid.get(named).status_code == 404
