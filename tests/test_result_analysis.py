import io
import json
import re
import tempfile
import unittest
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import Mock, patch
from urllib.error import HTTPError

from PIL import Image
from openpyxl import load_workbook
from pypdf import PdfReader, PdfWriter

from app import create_app, db
from app.telegram_client import DeliveryOutcome
from app.models import (
    GroupTest, NotificationConfig, Participation, PublicResult, ResultAnalysisRun, ResultFileDeletion, Tag, User,
)
from app.result_attachments import active_attachments, add_attachment, purge_removed_attachments, remove_attachment
from app.result_analysis.service import AnalysisConflict, apply_analysis_run, enqueue_analysis, persist_extraction
from app.result_analysis.jobs import process_next_run, process_run
from app.result_analysis.diagnostics import append_provider_diagnostic, read_provider_diagnostics
from app.result_analysis.providers.base import classify_sdk_error
from app.result_analysis.sources import (
    SourceError, TransientSourceError, _fetch_url, _safe_public_url, acquire_run_source, prepare_document,
)
from app.result_analysis.taxonomy import canonical_types_for_row, canonicalize_label
from app.result_analysis.types import (
    SCHEMA_VERSION, AnalysisDocument, AnalysisExtraction, ProviderCapabilities, validate_extraction,
)
from app.telegram_result_review import handle_review_callback, handle_review_reply, notify_review_ready


def extraction_payload(findings=None):
    return {
        'compound': 'Tirzepatide',
        'metadata': {
            'laboratory': 'Example Analytical',
            'batch_lot': 'LOT-7',
            'report_date': '2026-09-01',
            'sample_id': 'SAMPLE-2',
            'methods': ['HPLC', 'LC-MS'],
        },
        'findings': findings or [],
        'warnings': [],
    }


def finding(label, canonical, value, aggregate=False, confidence=0.98):
    return {
        'source_label': label,
        'canonical_type': canonical,
        'reported_value': value,
        'evidence': f'{label}: {value}',
        'page_number': 1,
        'confidence': confidence,
        'is_reported_aggregate': aggregate,
        'vial_identifier': None,
    }


def seroval_fixture(value):
    if isinstance(value, str):
        return {'t': 1, 's': value}
    if value is None or isinstance(value, bool):
        return {'t': 2, 's': 0 if value is None else 2 if value else 3}
    if isinstance(value, list):
        return {'t': 9, 'i': 0, 'a': [seroval_fixture(item) for item in value], 'o': 0}
    if isinstance(value, dict):
        return {'t': 10, 'i': 0, 'p': {
            'k': list(value), 'v': [seroval_fixture(item) for item in value.values()],
        }, 'o': 0}
    raise TypeError('Unsupported fixture value')


class ResultAnalysisTests(unittest.TestCase):
    def setUp(self):
        self.temp_dir = tempfile.TemporaryDirectory()
        db_path = Path(self.temp_dir.name) / 'test.db'
        self.diagnostic_log_path = Path(self.temp_dir.name) / 'result-analysis-diagnostics.log'
        self.app = create_app({
            'TESTING': True,
            'SQLALCHEMY_DATABASE_URI': f'sqlite:///{db_path}',
            'WTF_CSRF_ENABLED': False,
            'RESULT_ANALYSIS_DIAGNOSTIC_LOG_PATH': str(self.diagnostic_log_path),
            'RESULT_ANALYSIS_DIAGNOSTIC_LOG_MAX_BYTES': 4096,
        })
        self.context = self.app.app_context()
        self.context.push()
        db.create_all()
        self.user = User(username='analysis-admin', email='analysis@example.com', is_admin=True)
        self.user.set_password('secret-pass')
        db.session.add(self.user)
        db.session.add_all([
            NotificationConfig(key='result_analysis_openai_enabled', value='true'),
            NotificationConfig(key='result_analysis_openai_api_key', value='test-key'),
            NotificationConfig(key='result_analysis_openai_model', value='test-model'),
            NotificationConfig(key='storage_allowed_formats', value='JPEG,PNG,WEBP,GIF,PDF'),
            NotificationConfig(key='storage_max_upload_size_mb', value='20'),
        ])
        db.session.commit()

    def tearDown(self):
        db.session.remove()
        db.engine.dispose()
        self.context.pop()
        self.temp_dir.cleanup()

    def _group_test(self):
        test = GroupTest(
            title='Tirzepatide Test', compound='Tirzepatide', status='closed', created_by=self.user.id,
            results_image_key='result-images/group-tests/report.pdf',
            lab_test_details=[
                {'name': 'MASS, PURITY + ID', 'price': 360, 'vials_needed': 1},
                {'name': 'STERILITY', 'price': 290, 'vials_needed': 0, 'result': 'Pass'},
            ],
        )
        db.session.add(test)
        db.session.commit()
        return test

    def test_public_result_access_settings_protect_pages_and_certificates(self):
        published = PublicResult(
            title='Published report', results_link='https://lab.example/report',
            created_by=self.user.id, publication_status='published',
        )
        draft = PublicResult(title='Draft report', created_by=self.user.id, publication_status='pending')
        member = User(username='access-member', email='access-member@example.com')
        member.set_password('secret-pass')
        db.session.add_all([published, draft, member])
        db.session.flush()
        published_file = add_attachment(published, 'public/report.pdf', 'report.pdf', self.user.id)
        draft_file = add_attachment(draft, 'public/draft.pdf', 'draft.pdf', self.user.id)
        group = self._group_test()
        group_file = add_attachment(group, 'group/report.pdf', 'private.pdf', self.user.id)
        db.session.commit()

        guest = self.app.test_client()
        member_client = self.app.test_client()
        admin = self.app.test_client()

        def request(client, method, url, **kwargs):
            with self.app.app_context():
                return getattr(client, method)(url, **kwargs)

        request(member_client, 'post', '/login', data={'username': member.username, 'password': 'secret-pass'})
        request(admin, 'post', '/login', data={'username': self.user.username, 'password': 'secret-pass'})
        public_urls = [
            f'/public-results/{published.id}',
            f'/result-image/public/{published.id}',
            f'/result-attachments/{published_file.id}',
            f'/result-attachments/{published_file.id}?download=1',
        ]
        for url in public_urls:
            with self.subTest(default_private=url):
                response = request(guest, 'get', url)
                self.assertEqual(response.status_code, 302)
                self.assertIn('/login', response.location)

        settings_url = '/admin/public-results/access'
        self.assertIn('/login', request(guest, 'get', settings_url).location)
        settings = request(admin, 'get', settings_url).get_data(as_text=True)
        self.assertRegex(settings, r'<input[^>]*id="allow_anonymous"[^>]*>')
        self.assertNotRegex(settings, r'<input[^>]*id="allow_anonymous"[^>]*checked')
        denied = request(member_client, 'post', settings_url, data={'allow_anonymous': 'y'})
        self.assertEqual(denied.status_code, 302)
        self.assertIn('/dashboard', denied.location)
        self.assertIsNone(NotificationConfig.query.filter_by(key='public_results_allow_anonymous').first())
        self.assertEqual(request(admin, 'post', settings_url, data={'allow_anonymous': 'y'}).status_code, 302)
        self.assertEqual(NotificationConfig.query.filter_by(key='public_results_allow_anonymous').one().value, 'true')
        settings = request(admin, 'get', settings_url).get_data(as_text=True)
        self.assertRegex(settings, r'<input[^>]*checked[^>]*id="allow_anonymous"|<input[^>]*id="allow_anonymous"[^>]*checked')

        detail = request(guest, 'get', public_urls[0])
        self.assertEqual(detail.status_code, 200)
        body = detail.get_data(as_text=True)
        self.assertIn('href="https://lab.example/report"', body)
        self.assertIn(f'href="/result-attachments/{published_file.id}?download=1"', body)
        self.assertNotIn('Back to My Results', body)
        with patch('app.public_certificates.rendered_certificate', return_value=('pdf', b'watermarked')) as render:
            for url in public_urls[1:]:
                with self.subTest(anonymous_file=url):
                    response = request(guest, 'get', url)
                    self.assertEqual(response.status_code, 200)
                    self.assertEqual(response.data, b'watermarked')
            self.assertEqual(render.call_count, 3)

        for url in [
            f'/public-results/{draft.id}', f'/result-image/public/{draft.id}',
            f'/result-attachments/{draft_file.id}', f'/result-attachments/{draft_file.id}?download=1',
        ]:
            with self.subTest(draft=url):
                self.assertEqual(request(guest, 'get', url).status_code, 404)
                self.assertEqual(request(member_client, 'get', url).status_code, 404)
        self.assertEqual(request(admin, 'get', f'/public-results/{draft.id}').status_code, 200)
        for url in [f'/test/{group.id}/results', f'/result-image/group-test/{group.id}',
                    f'/result-attachments/{group_file.id}']:
            with self.subTest(group_private=url):
                response = request(guest, 'get', url)
                self.assertEqual(response.status_code, 302)
                self.assertIn('/login', response.location)

        self.assertEqual(request(admin, 'post', settings_url, data={}).status_code, 302)
        db.session.expire_all()
        self.assertEqual(NotificationConfig.query.filter_by(key='public_results_allow_anonymous').one().value, 'false')
        for url in public_urls:
            self.assertIn('/login', request(guest, 'get', url).location)
        NotificationConfig.query.filter_by(key='public_results_allow_anonymous').one().value = 'invalid'
        db.session.commit()
        self.assertIn('/login', request(guest, 'get', public_urls[0]).location)

    def test_public_result_listing_links_open_internal_page(self):
        external = PublicResult(title='External', results_link='https://lab.example/external', created_by=self.user.id)
        attached = PublicResult(title='Attached', results_link='https://lab.example/attached', created_by=self.user.id)
        db.session.add_all([external, attached])
        db.session.flush()
        attachment = add_attachment(attached, 'public/attached.pdf', 'attached.pdf', self.user.id)
        group = self._group_test()
        group.results_link = 'https://lab.example/group'
        db.session.commit()
        client = self.app.test_client()
        client.post('/login', data={'username': self.user.username, 'password': 'secret-pass'})

        listing = client.get('/my-results').get_data(as_text=True)
        for result in (external, attached):
            self.assertIn(f'href="/public-results/{result.id}"', listing)
            self.assertNotIn(f'href="{result.results_link}"', listing)
        self.assertIn(f'href="/result-attachments/{attachment.id}"', listing)
        self.assertIn('href="https://lab.example/group"', listing)
        admin_listing = client.get('/admin/public-results').get_data(as_text=True)
        self.assertIn(f'href="/public-results/{external.id}"', admin_listing)
        self.assertIn(f'href="/public-results/{attached.id}"', admin_listing)
        self.assertIn('href="https://lab.example/external"', client.get(f'/public-results/{external.id}').get_data(as_text=True))

    def test_batch_certificates_keep_separate_reviewed_findings_and_order(self):
        result = PublicResult(title='Two certificates', item_results=[], created_by=self.user.id)
        other = PublicResult(title='Other result', item_results=[], created_by=self.user.id)
        db.session.add_all([result, other, NotificationConfig(key='result_analysis_enabled', value='true')])
        db.session.commit()
        client = self.app.test_client()
        client.post('/login', data={'username': self.user.username, 'password': 'secret-pass'})
        url = f'/admin/results/public-result/{result.id}/certificates'
        with patch('app.result_attachments.upload_result_image', side_effect=['reports/one.pdf', 'reports/two.pdf']):
            response = client.post(url, data={
                'action': 'add', 'certificates': [(io.BytesIO(b'report one'), 'HPLC.pdf'),
                                                 (io.BytesIO(b'report two'), 'Endotoxin.pdf')],
            })
        self.assertEqual(response.status_code, 302)
        hplc, endo = active_attachments(result)
        for attachment, name, value in ((hplc, 'Purity', '99.4%'), (endo, 'Endotoxin', '0.2 EU/mL')):
            run = ResultAnalysisRun.query.filter_by(attachment_id=attachment.id).one()
            self.assertEqual(run.source_reference, attachment.storage_key)
            run.status = 'analyzing'
            persist_extraction(run, AnalysisExtraction(extraction_payload([finding(name, name, value)]), 'test-model'))
            db.session.commit()
            apply_analysis_run(run, {run.findings[0].id: {'accepted': True}}, self.user.id)
        self.assertEqual(client.post(f'/admin/results/public-result/{other.id}/certificates', data={
            'action': 'remove', 'attachment_id': hplc.id,
        }).status_code, 404)
        self.assertEqual(client.post(url, data={
            'action': 'update', 'attachment_id': hplc.id, 'label': 'HPLC identity and purity', 'position': 3,
        }).status_code, 302)
        detail = client.get(f'/public-results/{result.id}').get_data(as_text=True)
        cards = re.findall(r'<article.*?</article>', detail, flags=re.DOTALL)
        self.assertEqual(len(cards), 2)
        self.assertIn('Endotoxin.pdf', cards[0])
        self.assertIn('0.2 EU/mL', cards[0])
        self.assertNotIn('99.4%', cards[0])
        self.assertIn('HPLC identity and purity', cards[1])
        self.assertIn('99.4%', cards[1])
        self.assertNotIn('0.2 EU/mL', cards[1])
        self.assertIn('Endotoxin.pdf', client.get('/my-results').get_data(as_text=True))
        with patch('app.public_certificates.rendered_certificate', return_value=('pdf', b'watermarked')) as render:
            response = client.get(f'/result-attachments/{hplc.id}?download=1')
        self.assertEqual(response.data, b'watermarked')
        self.assertIn('attachment; filename=HPLC.pdf', response.headers['Content-Disposition'])
        render.assert_called_once_with(result.id, 'reports/one.pdf', self.user.id, result_label='Public Result')
        client.post(url, data={'action': 'remove', 'attachment_id': hplc.id})
        self.assertEqual(result.results_image_key, 'reports/two.pdf')
        self.assertEqual(client.get(f'/result-attachments/{hplc.id}').status_code, 404)
        self.assertEqual([item.id for item in active_attachments(result)], [endo.id])

    def test_batch_rejects_duplicate_and_rolls_back_partial_storage_failure(self):
        from app.storage import StorageUploadError
        result = PublicResult(title='Batch errors', item_results=[], created_by=self.user.id)
        db.session.add(result)
        db.session.commit()
        client = self.app.test_client()
        client.post('/login', data={'username': self.user.username, 'password': 'secret-pass'})
        url = f'/admin/results/public-result/{result.id}/certificates'
        with patch('app.result_attachments.upload_result_image') as upload:
            response = client.post(url, data={'action': 'add', 'certificates': [
                (io.BytesIO(b'same report'), 'a.pdf'), (io.BytesIO(b'same report'), 'b.pdf'),
            ]}, follow_redirects=True)
        self.assertIn('already included', response.get_data(as_text=True))
        upload.assert_not_called()
        with patch('app.result_attachments.upload_result_image', side_effect=['first.pdf', StorageUploadError('Storage rejected the second file')]), \
                patch('app.result_attachments.delete_result_image', return_value=True) as delete:
            response = client.post(url, data={'action': 'add', 'certificates': [
                (io.BytesIO(b'a'), 'a.pdf'), (io.BytesIO(b'b'), 'b.pdf'),
            ]}, follow_redirects=True)
        self.assertIn('Storage rejected the second file', response.get_data(as_text=True))
        delete.assert_called_once_with('first.pdf')
        self.assertEqual(active_attachments(result), [])
        self.assertIsNone(result.results_image_key)

    def test_batch_enforces_count_and_combined_size_before_upload(self):
        from app.result_attachments import add_attachment_batch
        from app.storage import StorageUploadError
        from werkzeug.datastructures import FileStorage

        group = self._group_test()
        files = [FileStorage(io.BytesIO(f'report {i}'.encode()), filename=f'{i}.pdf') for i in range(8)]
        with patch('app.result_attachments.upload_result_image') as upload:
            with self.assertRaisesRegex(StorageUploadError, 'at most 8'):
                add_attachment_batch(group, files, self.user.id)
            with patch('app.result_attachments.MAX_BATCH_BYTES', 12):
                with self.assertRaisesRegex(StorageUploadError, 'combined upload limit'):
                    add_attachment_batch(group, files[:2], self.user.id)
            upload.assert_not_called()
        self.assertEqual(active_attachments(group), [])

    def test_removed_source_survives_active_job_but_cannot_apply(self):
        group = self._group_test()
        primary = add_attachment(group, group.results_image_key, 'Primary.pdf', self.user.id)
        extra = add_attachment(group, 'other.pdf', 'Other.pdf', self.user.id)
        db.session.commit()
        run = enqueue_analysis(group, 'upload', requested_by_id=self.user.id)
        self.assertEqual(run.attachment_id, primary.id)
        remove_attachment(primary)
        remove_attachment(extra)
        db.session.commit()
        with patch('app.result_attachments.delete_result_image', return_value=True) as delete:
            purge_removed_attachments()
            delete.assert_called_once_with('other.pdf')
            self.assertIsNone(primary.purged_at)
            run.status = 'needs_review'
            db.session.commit()
            with self.assertRaisesRegex(AnalysisConflict, 'certificate .* removed'):
                apply_analysis_run(run, {}, self.user.id)
            purge_removed_attachments()
            self.assertIsNotNone(primary.purged_at)

    def test_private_certificate_and_export_require_paid_member(self):
        group = self._group_test()
        attachment = add_attachment(group, group.results_image_key, '=PRIVATE REPORT', self.user.id)
        member = User(username='certificate-member', email='certificate@example.com')
        member.set_password('secret-pass')
        db.session.add(member)
        db.session.flush()
        member_part = Participation(group_test_id=group.id, user_id=member.id, approved=True, paid_lab=False)
        db.session.add(member_part)
        db.session.commit()
        client = self.app.test_client()
        client.post('/login', data={'username': member.username, 'password': 'secret-pass'})
        file_url = f'/result-attachments/{attachment.id}'
        self.assertEqual(client.get(file_url).status_code, 403)
        self.assertNotIn('=PRIVATE REPORT', client.get('/my-results').get_data(as_text=True))
        export_url = f'/test/{group.id}/export'
        response = client.get(export_url)
        self.assertEqual(response.status_code, 200)
        self.assertNotIn('Certificates', load_workbook(io.BytesIO(response.data)).sheetnames)
        member_part.paid_lab = True
        db.session.commit()
        with patch('app.public_certificates.rendered_certificate', return_value=('pdf', b'watermarked')):
            self.assertEqual(client.get(file_url).data, b'watermarked')
        self.assertIn('=PRIVATE REPORT', client.get('/my-results').get_data(as_text=True))
        report_sheet = load_workbook(io.BytesIO(client.get(export_url).data))['Certificates']
        self.assertEqual(report_sheet['A2'].value, '=PRIVATE REPORT')
        self.assertEqual(report_sheet['A2'].data_type, 's')
        self.assertTrue(report_sheet['B2'].hyperlink.target.endswith(file_url))

    def test_taxonomy_recognizes_composite_rows_and_aliases(self):
        self.assertEqual(canonicalize_label('LAL endotoxin'), 'Endotoxin')
        self.assertEqual(canonical_types_for_row('MASS, PURITY + ID'), ['Identity', 'Purity', 'Mass'])
        self.assertIsNone(canonicalize_label('Unknown custom panel'))

    def test_taxonomy_recognizes_common_coa_labels_contextually(self):
        self.assertEqual(canonicalize_label('FTIR Identification and Composition Analysis'), 'Identity')
        self.assertEqual(canonicalize_label('HPLC Purity of Peptide Assay'), 'Purity')
        self.assertEqual(canonicalize_label('HPLC Potency Assay'), 'Net Content')
        self.assertEqual(canonical_types_for_row('HPLC Potency Assay'), ['Net Content'])
        self.assertEqual(canonicalize_label('Bacterial Endotoxins Test (USP <85>)'), 'Endotoxin')
        self.assertIsNone(canonicalize_label('Peptide-to-Excipients Ratio'))

    def test_extraction_validation_rejects_extra_fields_and_bounds_confidence(self):
        payload = extraction_payload([finding('Purity', 'Purity', '99.4%')])
        self.assertEqual(validate_extraction(payload)['findings'][0]['reported_value'], '99.4%')
        invalid = extraction_payload([finding('Purity', 'Purity', '99.4%', confidence=2)])
        with self.assertRaises(ValueError):
            validate_extraction(invalid)
        payload['unexpected'] = True
        with self.assertRaises(ValueError):
            validate_extraction(payload)

    def test_queue_is_idempotent_and_automatic_queue_honors_global_flag(self):
        test = self._group_test()
        self.assertIsNone(enqueue_analysis(test, 'upload', self.user.id, automatic=True))
        first = enqueue_analysis(test, 'upload', self.user.id, provider='openai')
        second = enqueue_analysis(test, 'upload', self.user.id, provider='openai')
        self.assertEqual(first.id, second.id)
        self.assertEqual(ResultAnalysisRun.query.count(), 1)

    def test_group_test_review_fills_blank_composite_and_never_overwrites(self):
        test = self._group_test()
        run = ResultAnalysisRun(
            group_test_id=test.id, source_kind='upload', source_reference=test.results_image_key,
            provider='openai', provider_model='test-model', status='analyzing', max_attempts=3,
        )
        db.session.add(run)
        db.session.flush()
        payload = extraction_payload([
            finding('Identity by LC-MS', 'Identity', 'Confirmed'),
            finding('Purity by HPLC', 'Purity', '99.4%'),
            finding('Net Mass', 'Mass', '10.2 mg', aggregate=True),
            finding('Sterility', 'Sterility', 'No growth'),
        ])
        persist_extraction(run, AnalysisExtraction(payload, 'test-model'))
        db.session.commit()
        fill = next(item for item in run.findings if item.proposed_action == 'fill')
        conflict = next(item for item in run.findings if item.proposed_action == 'conflict')
        self.assertEqual(fill.reported_value, 'Identity: Confirmed; Purity: 99.4%; Mass: 10.2 mg')
        count = apply_analysis_run(
            run,
            {
                fill.id: {'accepted': True, 'value': fill.reported_value},
                conflict.id: {'accepted': True, 'value': 'Must not replace'},
            },
            self.user.id,
            include_metadata=True,
        )
        self.assertEqual(count, 1)
        self.assertEqual(test.lab_test_details[0]['result'], fill.reported_value)
        self.assertEqual(test.lab_test_details[1]['result'], 'Pass')
        self.assertIn('<!-- result-analysis:start -->', test.description)

    def test_group_test_can_create_unmatched_canonical_row_but_not_unknown(self):
        test = self._group_test()
        run = ResultAnalysisRun(
            group_test_id=test.id, source_kind='upload', source_reference=test.results_image_key,
            provider='openai', provider_model='test-model', status='analyzing', max_attempts=3,
        )
        db.session.add(run)
        db.session.flush()
        payload = extraction_payload([
            finding('Endotoxin (USP <85>)', 'Endotoxin', '1.158 EU/mL'),
            finding('Fentanyl Screen', 'Unknown', 'Not Detected'),
        ])
        persist_extraction(run, AnalysisExtraction(payload, 'test-model'))
        db.session.commit()

        create = next(item for item in run.findings if item.canonical_type == 'Endotoxin')
        unknown = next(item for item in run.findings if item.canonical_type is None)
        self.assertEqual(create.proposed_action, 'create')
        self.assertEqual(unknown.proposed_action, 'unrecognized')

        count = apply_analysis_run(
            run,
            {
                create.id: {'accepted': True},
                unknown.id: {'accepted': True},
            },
            self.user.id,
        )

        self.assertEqual(count, 1)
        self.assertEqual(test.lab_test_details[-1], {
            'name': 'Endotoxin',
            'price': 0.0,
            'vials_needed': 0,
            'result': '1.158 EU/mL',
        })
        self.assertEqual(unknown.review_decision, 'rejected')

    def test_group_test_create_is_unchecked_and_rechecks_for_duplicate_rows(self):
        test = self._group_test()
        run = ResultAnalysisRun(
            group_test_id=test.id, source_kind='upload', source_reference=test.results_image_key,
            provider='openai', provider_model='test-model', status='analyzing', max_attempts=3,
        )
        db.session.add(run)
        db.session.flush()
        persist_extraction(run, AnalysisExtraction(
            extraction_payload([finding('Appearance', 'Appearance', 'Good')]),
            'test-model',
        ))
        db.session.commit()
        create = next(iter(run.findings))

        client = self.app.test_client()
        client.post('/login', data={'username': self.user.username, 'password': 'secret-pass'})
        response = client.get(f'/admin/result-analysis/{run.id}')
        html = response.get_data(as_text=True)
        checkbox = f'name="accept_{create.id}" value="yes"'
        self.assertIn(checkbox, html)
        self.assertNotIn(f'{checkbox} checked', html)

        test.lab_test_details = [
            *test.lab_test_details,
            {'name': 'Appearance', 'price': 25.0, 'vials_needed': 0},
        ]
        db.session.commit()
        with self.assertRaises(AnalysisConflict):
            apply_analysis_run(run, {create.id: {'accepted': True}}, self.user.id)

    def test_public_result_adds_only_new_canonical_rows(self):
        result = PublicResult(
            title='Public Tirzepatide', summary='Manual note', results_link='https://example.com/report.pdf',
            item_results=[{'name': 'Purity', 'result': '99.0%'}], created_by=self.user.id,
        )
        db.session.add(result)
        db.session.flush()
        run = ResultAnalysisRun(
            public_result_id=result.id, source_kind='link', source_reference=result.results_link,
            provider='openai', provider_model='test-model', status='analyzing', max_attempts=3,
        )
        db.session.add(run)
        db.session.flush()
        payload = extraction_payload([
            finding('HPLC Purity', 'Purity', '99.4%'),
            finding('Peptide Mass', 'Mass', '10.2 mg'),
        ])
        persist_extraction(run, AnalysisExtraction(payload, 'test-model'))
        db.session.commit()
        create = next(item for item in run.findings if item.proposed_action == 'create')
        conflict = next(item for item in run.findings if item.proposed_action == 'conflict')
        apply_analysis_run(
            run,
            {create.id: {'accepted': True}, conflict.id: {'accepted': True}},
            self.user.id,
            include_metadata=True,
        )
        self.assertEqual(result.item_results, [
            {'name': 'Purity', 'result': '99.0%'},
            {'name': 'Mass', 'result': '10.2 mg'},
        ])
        self.assertIn('Manual note', result.summary)
        self.assertIn('Analysis metadata:', result.summary)

    @patch('app.telegram_result_review.edit_telegram_message', return_value=True)
    @patch('app.telegram_result_review.delete_telegram_message_outcome', return_value=DeliveryOutcome(True, 'delivered'))
    @patch('app.telegram_result_review.send_telegram_interactive_message')
    def test_telegram_public_result_review_names_edits_and_publishes_in_thread(
            self, send_message, delete_message, edit_message):
        result = PublicResult(
            title='Pending COA review', results_link='https://example.com/coa.pdf', item_results=[],
            created_by=self.user.id, publication_status='needs_review', submission_platform='telegram',
            submission_chat_id='-10042', submission_thread_id='7', submission_message_id='10',
            review_state_json={'selected': {}, 'messages': [], 'submission_messages': ['11']},
        )
        db.session.add(result)
        db.session.flush()
        run = ResultAnalysisRun(
            public_result_id=result.id, source_kind='link', source_reference=result.results_link,
            provider='openai', provider_model='test-model', status='analyzing', max_attempts=3,
        )
        db.session.add(run)
        db.session.flush()
        persist_extraction(run, AnalysisExtraction(
            extraction_payload([finding('HPLC Potency Assay', 'Net Content', '67.9 mg')]),
            'test-model',
        ))
        db.session.commit()
        send_message.side_effect = ['20', '21', '22']
        self.assertTrue(notify_review_ready(run))

        ok, notice = handle_review_callback(self.user, '-10042', 7, f'ra:a:{run.id}')
        self.assertFalse(ok)
        self.assertEqual(notice, 'Set the Result name before publishing.')
        ok, _ = handle_review_callback(self.user, '-10042', 7, f'ra:n:{run.id}')
        self.assertTrue(ok)
        self.assertTrue(handle_review_reply(self.user, '-10042', 7, {
            'message_id': 30, 'text': 'Tirzepatide BT Labs',
            'reply_to_message': {'message_id': 21},
        }))
        finding_row = run.findings[0]
        ok, _ = handle_review_callback(self.user, '-10042', 7, f'ra:t:{run.id}:{finding_row.id}')
        self.assertTrue(ok)
        ok, _ = handle_review_callback(self.user, '-10042', 7, f'ra:a:{run.id}')
        self.assertTrue(ok)

        self.assertEqual(result.publication_status, 'published')
        self.assertEqual(result.title, 'Tirzepatide BT Labs')
        self.assertEqual(result.item_results, [{'name': 'Net Content', 'result': '67.9 mg'}])
        deleted = {(str(call.args[0]), str(call.args[1])) for call in delete_message.call_args_list}
        self.assertIn(('-10042', '10'), deleted)
        self.assertIn(('-10042', '11'), deleted)
        self.assertTrue(edit_message.called)

    @patch('app.telegram_result_review.delete_telegram_message_outcome', return_value=DeliveryOutcome(True, 'delivered'))
    @patch('app.telegram_result_review.edit_telegram_message', return_value=True)
    @patch('app.telegram_result_review.send_telegram_interactive_message', side_effect=['20', '21'])
    def test_telegram_approval_keeps_public_result_title_and_certificate_saved_on_web(
            self, send_message, edit_message, delete_message):
        old_key = 'reports/old.pdf'
        new_key = 'reports/replacement.pdf'
        result = PublicResult(
            title='Original COA', item_results=[], created_by=self.user.id,
            publication_status='needs_review', submission_platform='telegram', submission_chat_id='-10042',
            review_state_json={'title': 'Original COA', 'draft_results_image_key': old_key,
                               'draft_results_link': None},
        )
        db.session.add_all([result, NotificationConfig(key='result_analysis_enabled', value='true')])
        db.session.flush()
        original = add_attachment(result, old_key, 'Old.pdf', self.user.id)
        additional = add_attachment(result, 'reports/additional.pdf', 'Additional.pdf', self.user.id)
        db.session.flush()
        old_run = ResultAnalysisRun(
            public_result_id=result.id, attachment_id=original.id, source_kind='upload', source_reference=old_key,
            provider='openai', provider_model='test-model', status='needs_review',
        )
        db.session.add(old_run)
        db.session.commit()
        self.assertTrue(notify_review_ready(old_run))

        client = self.app.test_client()
        client.post('/login', data={'username': self.user.username, 'password': 'secret-pass'})
        with patch('app.routes.upload_result_image', return_value=new_key):
            response = client.post(f'/admin/public-results/{result.id}/edit', data={
                'title': 'Updated COA', 'tag_text': 'Updated tag',
                'results_link': 'https://example.com/updated.pdf',
                'results_image': (io.BytesIO(b'replacement certificate'), 'Replacement.pdf'),
            })
        self.assertEqual(response.status_code, 302)
        new_run = ResultAnalysisRun.query.filter_by(public_result_id=result.id, source_reference=new_key).one()
        new_run.status = 'analyzing'
        persist_extraction(new_run, AnalysisExtraction(
            extraction_payload([finding('Purity', 'Purity', '99.4%')]), 'test-model',
        ))
        db.session.commit()
        self.assertTrue(notify_review_ready(new_run))
        old_card_ok, _ = handle_review_callback(self.user, '-10042', None, f'ra:a:{old_run.id}', message_id=20)
        self.assertFalse(old_card_ok)
        ok, notice = handle_review_callback(self.user, '-10042', None, f'ra:a:{new_run.id}', message_id=21)
        self.assertTrue(ok, notice)

        self.assertEqual(result.title, 'Updated COA')
        self.assertEqual(result.tag_names(), 'Updated tag')
        self.assertEqual(result.results_link, 'https://example.com/updated.pdf')
        self.assertEqual(result.results_image_key, new_key)
        self.assertEqual([file.storage_key for file in active_attachments(result)], [additional.storage_key, new_key])
        self.assertEqual([entry.storage_key for entry in ResultFileDeletion.query.all()], [old_key])
        self.assertEqual(result.publication_status, 'published')
        self.assertIn('Result name: Updated COA', send_message.call_args.args[1])
        with patch('app.public_certificates.rendered_certificate', return_value=('pdf', b'watermarked')) as render:
            response = client.get(f'/result-image/public/{result.id}')
        self.assertEqual(response.data, b'watermarked')
        render.assert_called_once_with(result.id, new_key, self.user.id, result_label='Public Result')

    @patch('app.telegram_result_review.edit_telegram_message', return_value=True)
    def test_telegram_approval_distinguishes_stale_certificate_drafts_from_requested_removal(self, edit_message):
        for scenario in ('link_only_draft', 'replaced_certificate', 'requested_removal'):
            with self.subTest(scenario=scenario):
                old_key = 'reports/old.pdf' if scenario == 'replaced_certificate' else None
                current_key = f'reports/{scenario}.pdf'
                result = PublicResult(
                    title='Name saved on the web', item_results=[], created_by=self.user.id,
                    publication_status='needs_review', submission_platform='telegram', submission_chat_id='-10042',
                    review_message_id='20', review_state_json={'draft_results_image_key': old_key},
                )
                db.session.add(result)
                db.session.flush()
                if old_key:
                    old_certificate = add_attachment(result, old_key, 'Old.pdf', self.user.id)
                    db.session.flush()
                    remove_attachment(old_certificate)
                certificate = add_attachment(result, current_key, 'Current.pdf', self.user.id)
                db.session.flush()
                run = ResultAnalysisRun(
                    public_result_id=result.id, attachment_id=certificate.id, source_kind='upload',
                    source_reference=current_key, provider='openai', provider_model='test-model', status='needs_review',
                )
                if scenario != 'requested_removal':
                    result.review_state_json = dict(result.review_state_json, title='Old draft name')
                db.session.add(run)
                db.session.commit()

                remove_requested = scenario == 'requested_removal'
                if remove_requested:
                    ok, notice = handle_review_callback(self.user, '-10042', None, f'ra:unfile:{run.id}', message_id=20)
                    self.assertTrue(ok, notice)
                ok, notice = handle_review_callback(self.user, '-10042', None, f'ra:a:{run.id}', message_id=20)

                self.assertTrue(ok, notice)
                self.assertEqual(result.title, 'Name saved on the web')
                self.assertEqual(result.results_image_key, None if remove_requested else current_key)
                self.assertEqual(certificate.removed_at is not None, remove_requested)
                self.assertEqual(ResultFileDeletion.query.filter_by(storage_key=current_key).count(), int(remove_requested))

    def test_public_result_detail_includes_back_link_and_attached_pdf(self):
        result = PublicResult(
            title='Published COA', results_link='https://example.com/coa.pdf',
            results_image_key='result-images/public-results/report.pdf', item_results=[],
            created_by=self.user.id, publication_status='published',
        )
        db.session.add(result)
        db.session.commit()
        client = self.app.test_client()
        client.post('/login', data={'username': self.user.username, 'password': 'secret-pass'})
        response = client.get(f'/public-results/{result.id}')
        body = response.get_data(as_text=True)
        self.assertEqual(response.status_code, 200)
        self.assertIn('Back to My Results', body)
        self.assertIn('iframe', body)
        self.assertIn(f'/result-image/public/{result.id}', body)

    @patch('app.telegram_result_review.edit_telegram_message', return_value=True)
    def test_telegram_review_tags_use_paginated_save_workflow(self, edit_message):
        tags = [Tag(name=f'Tag {index:02d}', normalized_name=f'tag-{index:02d}') for index in range(12)]
        db.session.add_all(tags)
        result = PublicResult(
            title='Pending COA review', results_link='https://example.com/coa.pdf', item_results=[],
            created_by=self.user.id, publication_status='needs_review', submission_platform='telegram',
            submission_chat_id='-10042', review_state_json={'selected': {}, 'messages': []},
        )
        db.session.add(result)
        db.session.flush()
        run = ResultAnalysisRun(
            public_result_id=result.id, source_kind='link', source_reference=result.results_link,
            provider='openai', provider_model='test-model', status='needs_review', max_attempts=3,
        )
        db.session.add(run)
        db.session.flush()
        db.session.commit()

        ok, _ = handle_review_callback(self.user, '-10042', None, f'ra:tags:{run.id}:0')
        self.assertTrue(ok)
        tag_page = edit_message.call_args.args[3]
        tag_buttons = [button for row in tag_page['inline_keyboard'] for button in row if button['callback_data'].startswith(f'ra:tag:{run.id}:')]
        self.assertEqual(len(tag_buttons), 10)

        first_tag_id = tags[0].id
        ok, _ = handle_review_callback(self.user, '-10042', None, f'ra:tag:{run.id}:0:{first_tag_id}')
        self.assertTrue(ok)
        self.assertIn(first_tag_id, result.review_state_json['draft_tag_ids'])
        self.assertNotIn('tag_ids', result.review_state_json)

        ok, _ = handle_review_callback(self.user, '-10042', None, f'ra:tagsave:{run.id}')
        self.assertTrue(ok)
        self.assertEqual(result.review_state_json['tag_ids'], [first_tag_id])

    @patch('app.telegram_result_review.upload_result_image', return_value='result-images/public-results/added.pdf')
    @patch('app.telegram_result_review.download_telegram_photo')
    @patch('app.telegram_result_review.edit_telegram_message', return_value=True)
    @patch('app.telegram_result_review.send_telegram_interactive_message')
    def test_telegram_review_can_replace_cover_without_discarding_other_certificates(
            self, send_message, edit_message, download_photo, upload_image):
        result = PublicResult(
            title='Pending COA review', results_link='https://example.com/original.pdf', item_results=[],
            created_by=self.user.id, publication_status='needs_review', submission_platform='telegram',
            submission_chat_id='-10042', review_message_id='20',
            review_state_json={'title': 'Named COA', 'selected': {}, 'messages': []},
        )
        db.session.add(result)
        db.session.flush()
        original = add_attachment(result, 'original.pdf', 'Original certificate', self.user.id)
        additional = add_attachment(result, 'other.pdf', 'Additional certificate', self.user.id)
        run = ResultAnalysisRun(
            public_result_id=result.id, source_kind='link', source_reference=result.results_link,
            provider='openai', provider_model='test-model', status='needs_review', max_attempts=3,
        )
        db.session.add(run)
        db.session.flush()
        persist_extraction(run, AnalysisExtraction(
            extraction_payload([finding('Purity', 'Purity', '99.4%')]), 'test-model',
        ))
        db.session.commit()
        send_message.side_effect = ['30', '31']
        download_photo.return_value = io.BytesIO(b'pdf-bytes')
        download_photo.return_value.filename = 'added.pdf'

        ok, _ = handle_review_callback(self.user, '-10042', None, f'ra:source:{run.id}')
        self.assertTrue(ok)
        ok, _ = handle_review_callback(self.user, '-10042', None, f'ra:link:{run.id}')
        self.assertTrue(ok)
        self.assertTrue(handle_review_reply(self.user, '-10042', None, {
            'message_id': 40, 'text': 'https://example.com/new-report.pdf',
            'reply_to_message': {'message_id': 30},
        }))
        ok, _ = handle_review_callback(self.user, '-10042', None, f'ra:file:{run.id}')
        self.assertTrue(ok)
        self.assertTrue(handle_review_reply(self.user, '-10042', None, {
            'message_id': 41, 'document': {'file_id': 'file-1', 'file_name': 'added.pdf'},
            'reply_to_message': {'message_id': 31},
        }))
        self.assertEqual(result.review_state_json['draft_results_link'], 'https://example.com/new-report.pdf')
        self.assertEqual(result.review_state_json['draft_results_image_key'], 'result-images/public-results/added.pdf')

        ok, _ = handle_review_callback(self.user, '-10042', None, f'ra:sourcesave:{run.id}')
        self.assertTrue(ok)
        ok, _ = handle_review_callback(self.user, '-10042', None, f'ra:a:{run.id}')
        self.assertTrue(ok)
        self.assertEqual(result.results_link, 'https://example.com/new-report.pdf')
        self.assertEqual(result.results_image_key, 'result-images/public-results/added.pdf')
        self.assertEqual([attachment.label for attachment in active_attachments(result)],
                         [additional.label, 'added.pdf'])
        self.assertIsNotNone(original.removed_at)
        self.assertEqual(result.publication_status, 'published')

    @patch('app.result_analysis.sources.socket.getaddrinfo')
    def test_link_validation_rejects_private_resolution(self, getaddrinfo):
        getaddrinfo.return_value = [(2, 1, 6, '', ('127.0.0.1', 443))]
        with self.assertRaises(SourceError):
            _safe_public_url('https://example.test/report.pdf')
        with self.assertRaises(SourceError):
            _safe_public_url('file:///etc/passwd')
        with self.assertRaises(SourceError):
            _safe_public_url('https://example.test:0/report')
        with self.assertRaises(SourceError):
            _safe_public_url('https://example.test:bad/report')

    def _acquire_link(self, url):
        return acquire_run_source(
            SimpleNamespace(source_kind='link', source_reference=url),
            ProviderCapabilities(direct_pdf=True, image_media_types=('image/png', 'image/jpeg')),
            {'max_document_mb': 20, 'max_pdf_pages': 25, 'download_timeout_seconds': 20},
        )

    @patch('app.result_analysis.sources._fetch_url')
    def test_report_page_prefers_explicit_cross_host_download_over_logo(self, fetch):
        page = 'https://lab.example/verify/123'
        pdf_url = 'https://files.example/download?id=123'
        pdf = io.BytesIO()
        writer = PdfWriter()
        writer.add_blank_page(width=100, height=100)
        writer.write(pdf)
        html = (
            b'<html><img src="/logo.png"><p>Purity: 99.7%</p>'
            b'<a href="https://files.example/download?id=123">Download report</a></html>'
        )
        fetch.side_effect = [(html, 'text/html', page), (pdf.getvalue(), 'application/pdf', pdf_url)]

        document = self._acquire_link(page)

        self.assertEqual(document.content_type, 'application/pdf')
        self.assertEqual(document.raw_bytes, pdf.getvalue())
        self.assertEqual(fetch.call_args_list[1].args[0], pdf_url)
        self.assertEqual(fetch.call_count, 2)

    @patch('app.result_analysis.sources._fetch_url')
    def test_report_page_uses_text_when_download_fails_without_selecting_logo(self, fetch):
        page = 'https://lab.example/verify/123'
        html = (
            b'<html><img src="/logo.png"><p>Purity: 99.7%</p>'
            b'<a href="https://files.example/report.pdf">Download PDF</a></html>'
        )
        fetch.side_effect = [(html, 'text/html', page), TransientSourceError('Download unavailable.')]

        document = self._acquire_link(page)

        self.assertEqual(document.content_type, 'text/html')
        self.assertIn('Purity: 99.7%', document.source_text)
        self.assertEqual(fetch.call_count, 2)

    @patch('app.result_analysis.sources._fetch_url')
    def test_readable_report_is_not_replaced_by_inline_report_image(self, fetch):
        page = 'https://lab.example/coa/123'
        html = b'<html><p>Purity: 99.7%</p><img src="/coa/report.png"></html>'
        fetch.return_value = (html, 'text/html', page)

        document = self._acquire_link(page)

        self.assertEqual(document.content_type, 'text/html')
        self.assertIn('Purity: 99.7%', document.source_text)
        self.assertEqual(fetch.call_count, 1)

    @patch('app.result_analysis.sources._fetch_url')
    def test_image_only_page_ignores_logo_and_finds_single_report_image(self, fetch):
        page = 'https://lab.example/verify/123'
        image_url = 'https://lab.example/tests/img/123.png'
        image = io.BytesIO()
        Image.new('RGB', (2, 2), 'white').save(image, format='PNG')
        html = b'<html><img src="/logo.png"><img src="/tests/img/123.png"></html>'
        fetch.side_effect = [(html, 'text/html', page), (image.getvalue(), 'image/png', image_url)]

        document = self._acquire_link(page)

        self.assertEqual(document.raw_bytes, image.getvalue())
        self.assertEqual(fetch.call_args_list[1].args[0], image_url)

    @patch('app.result_analysis.sources._fetch_url')
    def test_unidentifiable_page_does_not_analyze_a_random_image(self, fetch):
        page = 'https://lab.example/verify/123'
        html = b'<html><title>Certificate</title><img src="/one.png"><img src="/two.png"></html>'
        fetch.return_value = (html, 'text/html', page)

        with self.assertRaisesRegex(SourceError, 'does not expose a readable report'):
            self._acquire_link(page)

        self.assertEqual(fetch.call_count, 1)

    @patch('app.result_analysis.sources._fetch_url')
    def test_embedded_report_can_use_extensionless_cross_host_url(self, fetch):
        page = 'https://lab.example/verify/123'
        document_url = 'https://files.example/document?id=123'
        pdf = io.BytesIO()
        writer = PdfWriter()
        writer.add_blank_page(width=100, height=100)
        writer.write(pdf)
        html = b'<html><iframe title="Certificate of Analysis" src="https://files.example/document?id=123"></iframe></html>'
        fetch.side_effect = [(html, 'text/html', page), (pdf.getvalue(), 'application/pdf', document_url)]

        self.assertEqual(self._acquire_link(page).raw_bytes, pdf.getvalue())

    @patch('app.result_analysis.sources._assert_public_peer')
    @patch('app.result_analysis.sources.socket.getaddrinfo')
    @patch('app.result_analysis.sources.build_opener')
    def test_external_report_candidate_cannot_fetch_private_address(self, build_opener, getaddrinfo, _peer):
        page = 'https://lab.example/verify/123'
        html = b'<html><a href="https://internal.example/report.pdf">Download report</a></html>'
        response = Mock()
        response.headers = Mock()
        response.headers.get.return_value = None
        response.headers.get_content_type.return_value = 'text/html'
        response.read.return_value = html
        response.geturl.return_value = page
        build_opener.return_value.open.return_value = response
        getaddrinfo.side_effect = lambda host, *_args, **_kwargs: [
            (2, 1, 6, '', ('127.0.0.1' if host == 'internal.example' else '8.8.8.8', 443))
        ]

        with self.assertRaisesRegex(SourceError, 'does not resolve to a public address'):
            self._acquire_link(page)

        self.assertEqual(build_opener.return_value.open.call_count, 1)

    @patch('app.result_analysis.sources._fetch_url')
    def test_ils_public_verification_uses_visible_report_data(self, fetch):
        page = 'https://portal.ils-lab.com/verify/abc123'
        data = {
            'product': 'Example', 'lotNumber': 'LOT-1', 'accessCode': 'private-code',
            'testResults': [
                {'analyte': 'Purity', 'result': '99.7', 'unit': '%', 'hiddenOnCertificate': False},
                {'analyte': 'Hidden test', 'result': '42', 'hiddenOnCertificate': True},
            ],
        }
        response = json.dumps({'result': {'data': {'json': data}}}).encode()
        fetch.side_effect = [(b'<html>Portal</html>', 'text/html', page),
                             (response, 'application/json', 'https://portal.ils-lab.com/api')]

        document = self._acquire_link(page)

        self.assertEqual(document.content_type, 'text/plain')
        self.assertIn('99.7', document.source_text)
        self.assertNotIn('Hidden test', document.source_text)
        self.assertNotIn('private-code', document.source_text)
        self.assertTrue(fetch.call_args_list[1].args[0].startswith(
            'https://portal.ils-lab.com/api/trpc/publicCoa.getByQrCode?'
        ))

    @patch('app.result_analysis.sources._fetch_url')
    def test_ils_additional_sections_are_not_silently_discarded(self, fetch):
        page = 'https://portal.ils-lab.com/verify/abc123'
        data = {'testResults': [{'analyte': 'Purity', 'result': '99%'}],
                'endotoxinResults': [{'result': 'Pass'}]}
        fetch.side_effect = [(b'<html>Portal</html>', 'text/html', page),
                             (json.dumps({'result': {'data': {'json': data}}}).encode(),
                              'application/json', page)]

        with self.assertRaisesRegex(SourceError, 'additional sections'):
            self._acquire_link(page)

    @patch('app.result_analysis.sources._fetch_url')
    def test_nexora_verification_fetches_report_pdf(self, fetch):
        page = 'https://nexoralaboratories.net/pages/coa?coa=NXL-2099-000001&code=ABCD-EFGH-IJKL'
        report_url = 'https://files.example/signed-report'
        pdf = io.BytesIO()
        writer = PdfWriter()
        writer.add_blank_page(width=100, height=100)
        writer.write(pdf)
        response = {'verified': True, 'status': 'active', 'view': {'available': True, 'url': report_url}}
        fetch.side_effect = [(b'<html>Portal</html>', 'text/html', page),
                             (json.dumps(response).encode(), 'application/json', 'https://example.test/api'),
                             (pdf.getvalue(), 'application/pdf', report_url)]

        document = self._acquire_link(page)

        self.assertEqual(document.raw_bytes, pdf.getvalue())
        verification_call = fetch.call_args_list[1]
        self.assertEqual(verification_call.args[0],
                         'https://yybhaobzcdgspmvybyaz.supabase.co/functions/v1/verify-coa')
        self.assertEqual(json.loads(verification_call.kwargs['data']),
                         {'coa_number': 'NXL-2099-000001', 'verification_code': 'ABCD-EFGH-IJKL'})
        self.assertFalse(verification_call.kwargs['allow_redirects'])
        self.assertEqual(fetch.call_args_list[2].args[0], report_url)

    @patch('app.result_analysis.sources._fetch_url')
    def test_nexora_rejects_revoked_or_unverified_reports(self, fetch):
        page = 'https://nexoralaboratories.net/pages/coa?coa=NXL-2099-000001&code=ABCD-EFGH-IJKL'
        for response in (
            {'verified': False, 'view': {'available': True, 'url': 'https://files.example/report.pdf'}},
            {'verified': True, 'status': 'revoked', 'view': {'available': True, 'url': 'https://files.example/report.pdf'}},
            {'verified': True, 'status': 'superseded', 'view': {'available': True, 'url': 'https://files.example/report.pdf'}},
            {'verified': True, 'status': 'under_correction', 'view': {'available': True, 'url': 'https://files.example/report.pdf'}},
        ):
            with self.subTest(response=response):
                fetch.reset_mock()
                fetch.side_effect = [(b'<html>Portal</html>', 'text/html', page),
                                     (json.dumps(response).encode(), 'application/json', page)]
                with self.assertRaises(SourceError) as error:
                    self._acquire_link(page)
                self.assertNotIn('ABCD-EFGH-IJKL', str(error.exception))
                self.assertEqual(fetch.call_count, 2)

    @patch('app.result_analysis.sources._fetch_url')
    def test_nexora_rejects_ambiguous_verification_parameters(self, fetch):
        page = 'https://nexoralaboratories.net/pages/coa?coa=NXL-2099-000001&code=ABCD-EFGH-IJKL&code=OTHER'
        fetch.return_value = (b'<html>Portal</html>', 'text/html', page)
        with self.assertRaisesRegex(SourceError, 'incomplete'):
            self._acquire_link(page)
        self.assertEqual(fetch.call_count, 1)

    @patch('app.result_analysis.sources._fetch_url')
    def test_nexora_rejects_non_pdf_verification_result(self, fetch):
        page = 'https://nexoralaboratories.net/pages/coa?coa=NXL-2099-000001&code=ABCD-EFGH-IJKL'
        report_url = 'https://files.example/report'
        response = {'verified': True, 'view': {'available': True, 'url': report_url}}
        fetch.side_effect = [(b'<html>Portal</html>', 'text/html', page),
                             (json.dumps(response).encode(), 'application/json', page),
                             (b'<html>Not a report</html>', 'text/html', report_url)]
        with self.assertRaisesRegex(SourceError, 'not a PDF'):
            self._acquire_link(page)

    @patch('app.result_analysis.sources._fetch_url')
    def test_sterigenix_uses_published_public_report(self, fetch):
        page = 'https://sterigenixanalytical.com/verify/RPT-2099-123'
        html = b'<html><link rel="modulepreload" href="/assets/public-coa.functions-NEW.js"></html>'
        function_id = 'a' * 64
        module = f'const c=e({{method:"GET"}}).handler(a("{function_id}"));'.encode()
        report = {
            'is_published': True, 'status': 'released', 'product_name': 'Example',
            'report_number': 'RPT-2099-123', 'analyst_name': 'Private name',
            'sections': [{
                'key': 'one', 'title': 'Test Results', 'method': [], 'summary': '',
                'identity': [], 'page_label': '', 'report_label': '',
                'tables': [{'title': 'Results', 'columns': ['Test', 'Result'],
                            'rows': [{'cells': ['Purity', '99.7%'], 'status': 'PASS'}]}],
            }],
        }
        response = json.dumps(seroval_fixture({'result': report, 'error': None, 'context': {}})).encode()
        fetch.side_effect = [(html, 'text/html', page), (module, 'text/javascript', page),
                             (response, 'application/json', page)]

        document = self._acquire_link(page)

        self.assertEqual(document.content_type, 'text/plain')
        self.assertIn('99.7%', document.source_text)
        self.assertNotIn('Private name', document.source_text)
        self.assertIn('/_serverFn/' + function_id + '?', fetch.call_args_list[2].args[0])
        self.assertFalse(fetch.call_args_list[2].kwargs['allow_redirects'])
        self.assertEqual(fetch.call_args_list[2].kwargs['headers']['x-tsr-serverFn'], 'true')

    @patch('app.result_analysis.sources._fetch_url')
    def test_sterigenix_rejects_unpublished_report(self, fetch):
        page = 'https://sterigenixanalytical.com/verify/RPT-2099-123'
        html = b'<html><link rel="modulepreload" href="/assets/public-coa.functions-NEW.js"></html>'
        module = f'const c=e({{method:"GET"}}).handler(a("{"b" * 64}"));'.encode()
        response = json.dumps(seroval_fixture({
            'result': {'is_published': False, 'status': 'draft'}, 'error': None, 'context': {},
        })).encode()
        fetch.side_effect = [(html, 'text/html', page), (module, 'text/javascript', page),
                             (response, 'application/json', page)]
        with self.assertRaisesRegex(SourceError, 'not available for public analysis'):
            self._acquire_link(page)

    @patch('app.result_analysis.sources._fetch_url')
    def test_sterigenix_rejects_non_displayed_sections(self, fetch):
        page = 'https://sterigenixanalytical.com/verify/RPT-2099-123'
        html = b'<html><link rel="modulepreload" href="/assets/public-coa.functions-NEW.js"></html>'
        module = f'const c=e({{method:"GET"}}).handler(a("{"b" * 64}"));'.encode()
        report = {
            'is_published': True, 'status': 'released',
            'sections': [{'key': 'one', 'title': 'Internal Details', 'method': [], 'summary': '',
                          'identity': [], 'tables': [], 'page_label': '', 'report_label': ''}],
        }
        response = json.dumps(seroval_fixture({'result': report, 'error': None, 'context': {}})).encode()
        fetch.side_effect = [(html, 'text/html', page), (module, 'text/javascript', page),
                             (response, 'application/json', page)]
        with self.assertRaisesRegex(SourceError, 'unsupported sections'):
            self._acquire_link(page)

    @patch('app.result_analysis.sources._fetch_url')
    def test_sterigenix_does_not_fetch_untrusted_module_host(self, fetch):
        page = 'https://sterigenixanalytical.com/verify/RPT-2099-123'
        html = b'<html><link rel="modulepreload" href="https://other.example/assets/public-coa.functions-X.js"></html>'
        fetch.return_value = (html, 'text/html', page)
        with self.assertRaisesRegex(SourceError, 'unsupported format'):
            self._acquire_link(page)
        self.assertEqual(fetch.call_count, 1)

    @patch('app.result_analysis.sources._safe_public_url')
    @patch('app.result_analysis.sources.build_opener')
    def test_verification_post_does_not_follow_redirects(self, build_opener, _safe_url):
        url = 'https://lab.example/verify'
        build_opener.return_value.open.side_effect = HTTPError(
            url, 307, 'Redirect', {'Location': 'https://other.example/'}, None,
        )
        with self.assertRaisesRegex(SourceError, 'redirected unexpectedly'):
            _fetch_url(url, 1024, 5, data=b'example-verification', allow_redirects=False)
        self.assertEqual(build_opener.return_value.open.call_count, 1)

    @patch('app.result_analysis.sources._safe_public_url')
    @patch('app.result_analysis.sources.build_opener')
    def test_verification_rate_limit_is_retryable(self, build_opener, _safe_url):
        url = 'https://lab.example/verify'
        build_opener.return_value.open.side_effect = HTTPError(url, 429, 'Too Many Requests', {}, None)
        with self.assertRaises(TransientSourceError):
            _fetch_url(url, 1024, 5, data=b'example-verification', allow_redirects=False)

    @patch('app.result_analysis.sources._safe_public_url')
    @patch('app.result_analysis.sources.build_opener')
    def test_access_denial_reports_browser_verification(self, build_opener, _safe_url):
        url = 'https://lab.example/report'
        build_opener.return_value.open.side_effect = HTTPError(url, 403, 'Forbidden', {}, None)
        with self.assertRaisesRegex(SourceError, 'denied access or requires browser verification'):
            _fetch_url(url, 1024, 5)

    def test_gif_analysis_uses_first_frame_and_storage_allowlist(self):
        output = io.BytesIO()
        first = Image.new('RGB', (2, 2), 'red')
        second = Image.new('RGB', (2, 2), 'blue')
        first.save(output, format='GIF', save_all=True, append_images=[second])
        settings = {'max_document_mb': 20, 'max_pages': 25}
        document = prepare_document(output.getvalue(), 'image/gif', settings)
        self.assertEqual(document.content_type, 'image/png')
        self.assertTrue(document.raw_bytes.startswith(b'\x89PNG'))

    def test_pdf_analysis_accepts_recoverable_cross_reference_errors(self):
        output = io.BytesIO()
        writer = PdfWriter()
        writer.add_blank_page(width=100, height=100)
        writer.write(output)
        recoverable_pdf = re.sub(br'startxref\n\d+', b'startxref\n0', output.getvalue())

        document = prepare_document(
            recoverable_pdf,
            'application/pdf',
            {'max_document_mb': 20, 'max_pages': 25},
        )

        self.assertEqual(document.content_type, 'application/pdf')
        self.assertEqual(document.raw_bytes, recoverable_pdf)

    def test_pdf_analysis_accepts_empty_password_for_direct_and_rendered_providers(self):
        import pymupdf

        with pymupdf.open() as pdf:
            page = pdf.new_page()
            page.insert_text((72, 72), 'Certificate result 98.7%')
            original = pdf.tobytes()
        writer = PdfWriter(clone_from=PdfReader(io.BytesIO(original)))
        writer.encrypt('', owner_password='owner-secret', algorithm='AES-256')
        output = io.BytesIO()
        writer.write(output)
        encrypted = output.getvalue()
        settings = {'max_document_mb': 20, 'max_pages': 25}

        direct = prepare_document(encrypted, 'application/pdf', settings)
        rendered = prepare_document(encrypted, 'application/pdf', settings, render_pdf=True)
        normalized = PdfReader(io.BytesIO(direct.raw_bytes))
        self.assertFalse(normalized.is_encrypted)
        self.assertIn('Certificate result 98.7%', normalized.pages[0].extract_text())
        self.assertIn('Certificate result 98.7%', direct.source_text)
        self.assertEqual(direct.sha256, rendered.sha256)
        self.assertEqual(direct.raw_bytes, rendered.raw_bytes)
        self.assertEqual(len(rendered.pages), 1)
        self.assertTrue(rendered.pages[0].image_bytes.startswith(b'\x89PNG'))
        with patch('pypdf.PdfReader', side_effect=ValueError('unsupported PDF structure')):
            fallback = prepare_document(encrypted, 'application/pdf', settings)
        self.assertFalse(PdfReader(io.BytesIO(fallback.raw_bytes)).is_encrypted)
        self.assertIn('Certificate result 98.7%', fallback.source_text)
        with self.assertRaisesRegex(SourceError, 'between 1 and 0 pages'):
            prepare_document(encrypted, 'application/pdf', {**settings, 'max_pages': 0})
        with patch('app.result_analysis.sources._max_source_bytes', return_value=128):
            with self.assertRaisesRegex(SourceError, 'normalized PDF exceeds'):
                prepare_document(encrypted, 'application/pdf', settings)

    def test_pdf_analysis_rejects_nonempty_password_with_parser_and_fallback(self):
        writer = PdfWriter()
        writer.add_blank_page(width=100, height=100)
        writer.encrypt('required-secret', owner_password='owner-secret', algorithm='AES-256')
        output = io.BytesIO()
        writer.write(output)
        settings = {'max_document_mb': 20, 'max_pages': 25}

        with self.assertRaisesRegex(SourceError, 'Password-protected PDF'):
            prepare_document(output.getvalue(), 'application/pdf', settings)
        with patch('pypdf.PdfReader', side_effect=ValueError('unsupported PDF structure')):
            with self.assertRaisesRegex(SourceError, 'Password-protected PDF'):
                prepare_document(output.getvalue(), 'application/pdf', settings, render_pdf=True)

    @patch('pypdf.PdfReader', side_effect=ValueError('unsupported PDF structure'))
    def test_pdf_analysis_falls_back_to_page_renderer(self, _pdf_reader):
        output = io.BytesIO()
        writer = PdfWriter()
        writer.add_blank_page(width=100, height=100)
        writer.write(output)

        document = prepare_document(
            output.getvalue(),
            'application/pdf',
            {'max_document_mb': 20, 'max_pages': 25},
        )

        self.assertEqual(document.content_type, 'application/pdf')

    def test_analysis_admin_routes_require_admin_and_preserve_masked_secret(self):
        member = User(username='analysis-member', email='member@example.com')
        member.set_password('secret-pass')
        db.session.add(member)
        db.session.commit()
        client = self.app.test_client()
        client.post('/login', data={'username': member.username, 'password': 'secret-pass'})
        response = client.get('/admin/settings/result-analysis', follow_redirects=False)
        self.assertEqual(response.status_code, 302)
        self.assertIn('/dashboard', response.headers['Location'])

        client.get('/logout')
        client.post('/login', data={'username': self.user.username, 'password': 'secret-pass'})
        response = client.get('/admin/settings/result-analysis')
        self.assertEqual(response.status_code, 200)
        self.assertIn('Result Analysis Settings', response.get_data(as_text=True))
        response = client.post('/admin/settings/result-analysis', data={
            'enabled': 'y',
            'active_provider': 'openai',
            'openai_enabled': 'y',
            'openai_api_key': '••••••••••••',
            'openai_model': 'test-model',
            'xai_api_key': '',
            'xai_model': 'grok-test',
            'anthropic_api_key': '',
            'anthropic_model': 'claude-test',
            'max_document_mb': '20',
            'max_pdf_pages': '25',
            'download_timeout_seconds': '20',
            'max_attempts': '3',
            'submit': 'Save Result Analysis Settings',
        }, follow_redirects=False)
        self.assertEqual(response.status_code, 302)
        saved_key = NotificationConfig.query.filter_by(key='result_analysis_openai_api_key').first()
        self.assertEqual(saved_key.value, 'test-key')

    def test_provider_diagnostic_log_redacts_secrets_and_stays_bounded(self):
        class FakeBadRequest(Exception):
            status_code = 400
            request_id = 'req_diagnostic_123'
            body = {
                'error': {
                    'code': 'unsupported_parameter',
                    'param': 'max_output_tokens',
                    'message': 'Bad request using sk-proj-supersecret1234567890',
                },
            }

        error = classify_sdk_error(FakeBadRequest('Bearer another-secret-value'))
        append_provider_diagnostic('openai', 'connection_test', 'gpt-test', 'failed', exception=error)
        contents = read_provider_diagnostics()
        entry = json.loads(contents.strip())
        self.assertEqual(entry['status_code'], 400)
        self.assertEqual(entry['error_code'], 'unsupported_parameter')
        self.assertEqual(entry['error_param'], 'max_output_tokens')
        self.assertEqual(entry['request_id'], 'req_diagnostic_123')
        self.assertIn('[REDACTED]', entry['detail'])
        self.assertNotIn('supersecret', contents)

        for index in range(100):
            append_provider_diagnostic(
                'openai', 'connection_test', 'gpt-test', 'failed',
                exception=ValueError(f'bounded-entry-{index}-' + ('x' * 500)),
            )
        self.assertLessEqual(self.diagnostic_log_path.stat().st_size, 4096)
        self.assertIn('bounded-entry-99', read_provider_diagnostics())

    @patch('app.routes.build_provider')
    def test_connection_failure_diagnostic_is_admin_visible(self, build_provider):
        class FakeNotFound(Exception):
            status_code = 404
            request_id = 'req_visible_456'
            body = {
                'error': {
                    'code': 'model_not_found',
                    'message': 'Model is unavailable. <script>alert(1)</script>',
                },
            }

        build_provider.return_value.test_connection.side_effect = classify_sdk_error(FakeNotFound())
        client = self.app.test_client()
        client.post('/login', data={'username': self.user.username, 'password': 'secret-pass'})
        with self.assertLogs(self.app.logger, level='ERROR') as logs:
            response = client.post('/admin/settings/result-analysis/test/openai', follow_redirects=True)
        self.assertIn('operation=connection_test provider=openai outcome=failed', logs.output[0])
        self.assertIn('http_status=404', logs.output[0])
        self.assertNotIn('Model is unavailable', str(logs.output))
        page = response.get_data(as_text=True)
        self.assertEqual(response.status_code, 200)
        self.assertIn('Recent Provider Diagnostics', page)
        self.assertIn('req_visible_456', page)
        self.assertIn('model_not_found', page)
        self.assertIn('Model is unavailable.', page)
        self.assertNotIn('<script>alert(1)</script>', page)
        self.assertIn('&lt;script&gt;alert(1)&lt;/script&gt;', page)

    @patch('app.result_analysis.jobs.acquire_run_source')
    @patch('app.result_analysis.jobs.build_provider')
    def test_worker_failure_logs_retry_then_final_error_without_private_data(self, build, acquire):
        run = enqueue_analysis(self._group_test(), 'upload', self.user.id, provider='openai')
        run.max_attempts = 2
        db.session.commit()
        acquire.return_value = AnalysisDocument('image/png', b'private-certificate', 'a' * 64)
        error = RuntimeError('private-provider-response')
        error.status_code = 429
        build.return_value.analyze.side_effect = classify_sdk_error(error)
        with self.assertLogs(self.app.logger, level='WARNING') as logs:
            self.assertEqual(process_next_run().status, 'queued')
            run.next_attempt_at = None
            db.session.commit()
            self.assertEqual(process_next_run().status, 'failed')
        self.assertEqual(len(logs.output), 2)
        self.assertIn('outcome=retry_scheduled', logs.output[0])
        self.assertIn('outcome=failed', logs.output[1])
        self.assertEqual(logs.records[1].levelname, 'ERROR')
        for attempt, line in enumerate(logs.output, start=1):
            self.assertIn('operation=report_analysis provider=openai', line)
            self.assertIn('http_status=429', line)
            self.assertIn(f'run_id={run.id} attempt={attempt}', line)
            for secret in ('private-', 'Tirzepatide', 'report.pdf', 'test-key'):
                self.assertNotIn(secret, line)

    @patch('app.result_analysis.jobs.acquire_run_source')
    @patch('app.result_analysis.jobs.build_provider')
    def test_worker_source_failure_logs_only_metadata(self, build, acquire):
        enqueue_analysis(self._group_test(), 'upload', self.user.id)
        acquire.side_effect = SourceError('private-document-url')
        with self.assertLogs(self.app.logger, level='ERROR') as logs:
            self.assertEqual(process_next_run().status, 'failed')
        self.assertIn('operation=report_source', logs.output[0])
        self.assertIn('reason=source_error', logs.output[0])
        self.assertNotIn('private-document-url', str(logs.output))

    def test_admin_can_queue_link_and_open_review_without_provider_call(self):
        result = PublicResult(
            title='Queued Result', results_link='https://example.com/report.pdf',
            item_results=[], created_by=self.user.id,
        )
        db.session.add(result)
        db.session.commit()
        client = self.app.test_client()
        client.post('/login', data={'username': self.user.username, 'password': 'secret-pass'})
        response = client.post(
            f'/admin/result-analysis/public-result/{result.id}/queue/link',
            data={'provider': 'openai'},
            follow_redirects=False,
        )
        self.assertEqual(response.status_code, 302)
        run = ResultAnalysisRun.query.filter_by(public_result_id=result.id).one()
        self.assertEqual(run.status, 'queued')
        self.assertTrue(run.bypass_duplicate_check)
        review = client.get(f'/admin/result-analysis/{run.id}')
        self.assertEqual(review.status_code, 200)
        self.assertIn(f'Run {run.id}', review.get_data(as_text=True))

    def test_action_queue_surfaces_analysis_reviews_and_failures(self):
        group_test = self._group_test()
        public_result = PublicResult(
            title='Failed Public Analysis',
            results_link='https://example.com/failed-report.pdf',
            item_results=[],
            created_by=self.user.id,
        )
        hidden_result = PublicResult(
            title='Already Applied Analysis',
            results_link='https://example.com/applied-report.pdf',
            item_results=[],
            created_by=self.user.id,
        )
        db.session.add_all([public_result, hidden_result])
        db.session.flush()
        review_run = ResultAnalysisRun(
            group_test_id=group_test.id, source_kind='upload', source_reference=group_test.results_image_key,
            provider='openai', provider_model='review-model', status='analyzing', max_attempts=3,
        )
        failed_run = ResultAnalysisRun(
            public_result_id=public_result.id, source_kind='link', source_reference=public_result.results_link,
            provider='openai', provider_model='failure-model', status='failed', max_attempts=3,
            error_code='provider_error', error_message='Provider requires administrator attention.',
        )
        applied_run = ResultAnalysisRun(
            public_result_id=hidden_result.id, source_kind='link', source_reference=hidden_result.results_link,
            provider='openai', provider_model='applied-model', status='applied', max_attempts=3,
        )
        db.session.add_all([review_run, failed_run, applied_run])
        db.session.flush()
        persist_extraction(
            review_run,
            AnalysisExtraction(extraction_payload([finding('Purity', 'Purity', '99.4%')]), 'review-model'),
        )
        db.session.commit()

        client = self.app.test_client()
        client.post('/login', data={'username': self.user.username, 'password': 'secret-pass'})
        response = client.get('/admin/action-queue?status=recruiting')
        page = response.get_data(as_text=True)

        self.assertEqual(response.status_code, 200)
        self.assertIn('Tirzepatide Test', page)
        self.assertIn('Review Findings', page)
        self.assertIn('Failed Public Analysis', page)
        self.assertIn('Provider requires administrator attention.', page)
        self.assertIn('Inspect Failure', page)
        self.assertIn('Acknowledge', page)
        self.assertNotIn('Already Applied Analysis', page)

        acknowledge = client.post(
            f'/admin/result-analysis/{failed_run.id}/acknowledge-failure',
            follow_redirects=True,
        )
        self.assertEqual(acknowledge.status_code, 200)
        self.assertNotIn('Failed Public Analysis', acknowledge.get_data(as_text=True))
        db.session.refresh(failed_run)
        self.assertEqual(failed_run.status, 'failed')
        self.assertEqual(failed_run.reviewed_by_id, self.user.id)
        self.assertIsNotNone(failed_run.reviewed_at)

    @patch('app.result_analysis.jobs.acquire_run_source')
    @patch('app.result_analysis.jobs.build_provider')
    def test_worker_claims_and_processes_run_with_mocked_provider(self, build_provider, acquire_source):
        test = self._group_test()
        run = enqueue_analysis(test, 'upload', self.user.id, provider='openai')
        document = AnalysisDocument('image/png', b'png-bytes', 'a' * 64)
        acquire_source.return_value = document

        provider = build_provider.return_value
        provider.capabilities = ProviderCapabilities(True, ('image/png',))
        provider.analyze.return_value = AnalysisExtraction(
            extraction_payload([finding('Purity', 'Purity', '99.4%')]),
            'mock-model',
            request_id='request-1',
            usage={'input_tokens': 10, 'output_tokens': 5},
        )
        processed = process_next_run()
        self.assertEqual(processed.id, run.id)
        self.assertEqual(processed.status, 'needs_review')
        self.assertEqual(processed.source_sha256, 'a' * 64)
        self.assertEqual(processed.usage_json['request_id'], 'request-1')
        self.assertEqual(len(processed.findings), 1)

    @patch('app.telegram_result_review.notify_review_ready')
    @patch('app.result_analysis.jobs.acquire_run_source')
    @patch('app.result_analysis.jobs.build_provider')
    def test_web_reanalysis_keeps_published_telegram_result_visible(self, build_provider, acquire_source, notify_review):
        result = PublicResult(title='Published Telegram report', results_link='https://lab.example/report',
                              created_by=self.user.id, submission_platform='telegram')
        db.session.add(result)
        db.session.commit()
        client = self.app.test_client()
        client.post('/login', data={'username': self.user.username, 'password': 'secret-pass'})
        queue_url = f'/admin/result-analysis/public-result/{result.id}/queue/link'
        self.assertEqual(client.post(queue_url).status_code, 302)
        acquire_source.return_value = AnalysisDocument('image/png', b'png-bytes', 'a' * 64)
        provider = build_provider.return_value
        provider.capabilities = ProviderCapabilities(True, ('image/png',))
        provider.analyze.return_value = AnalysisExtraction(
            extraction_payload([finding('Purity', 'Purity', '99.4%')]), 'test-model',
        )
        run = process_next_run()
        self.assertEqual(run.status, 'needs_review')
        self.assertIn(result.title, client.get('/my-results').get_data(as_text=True))
        response = client.post(f'/admin/result-analysis/{run.id}/apply',
                               data={f'accept_{run.findings[0].id}': 'yes'})
        self.assertEqual(response.status_code, 302)
        self.assertIn('99.4%', client.get('/my-results').get_data(as_text=True))

        self.assertEqual(client.post(queue_url).status_code, 302)
        acquire_source.side_effect = SourceError('Invalid report source.')
        self.assertEqual(process_next_run().status, 'failed')
        self.assertEqual(result.publication_status, 'published')
        notify_review.assert_not_called()

    def test_web_editor_shows_and_changes_publication_status(self):
        for platform, original_status in [('telegram', 'needs_review'), (PublicResult.TELEGRAM_DRAFT, 'published')]:
            with self.subTest(platform=platform):
                result = PublicResult(title=f'Report from {platform}', results_link='https://lab.example/report',
                                      created_by=self.user.id, submission_platform=platform,
                                      publication_status=original_status)
                db.session.add(result)
                db.session.commit()
                posted_at = result.posted_at
                client = self.app.test_client()
                client.post('/login', data={'username': self.user.username, 'password': 'secret-pass'})
                edit_url = f'/admin/public-results/{result.id}/edit'
                page = client.get(edit_url).get_data(as_text=True)
                self.assertIn('Publication status', page)
                self.assertIn(original_status.replace('_', ' ').title() + '</span>', page)
                form = {'title': result.title, 'results_link': result.results_link}

                self.assertEqual(client.post(edit_url, data=form).status_code, 302)
                self.assertEqual(result.publication_status, original_status)
                self.assertEqual(client.post(edit_url, data=dict(form, publication_change='unpublished')).status_code, 302)
                self.assertEqual(result.publication_status, 'unpublished')
                self.assertEqual(client.get(edit_url).status_code, 200)
                self.assertNotIn(result.title, client.get('/my-results').get_data(as_text=True))
                self.assertEqual(client.post(edit_url, data=dict(form, publication_change='published')).status_code, 302)
                self.assertEqual(result.publication_status, 'published')
                self.assertEqual(result.posted_at, posted_at)
                self.assertIn(result.title, client.get('/my-results').get_data(as_text=True))

    @patch('app.result_analysis.jobs.acquire_run_source')
    @patch('app.result_analysis.jobs.build_provider')
    def test_manual_run_bypasses_completed_source_duplicate(self, build_provider, acquire_source):
        test = self._group_test()
        prior = ResultAnalysisRun(
            group_test_id=test.id, source_kind='upload', source_reference=test.results_image_key,
            source_sha256='a' * 64, provider='openai', provider_model='test-model',
            schema_version=SCHEMA_VERSION, status='applied', max_attempts=3,
        )
        db.session.add(prior)
        db.session.commit()
        run = enqueue_analysis(
            test, 'upload', self.user.id, provider='openai', bypass_duplicate_check=True,
        )
        document = AnalysisDocument('image/png', b'png-bytes', 'a' * 64)
        acquire_source.return_value = document
        provider = build_provider.return_value
        provider.capabilities = ProviderCapabilities(True, ('image/png',))
        provider.analyze.return_value = AnalysisExtraction(
            extraction_payload([finding('Purity', 'Purity', '99.4%')]),
            'test-model',
        )

        process_run(run)

        self.assertEqual(run.status, 'needs_review')
        provider.analyze.assert_called_once()

    @patch('app.result_analysis.jobs.acquire_run_source')
    @patch('app.result_analysis.jobs.build_provider')
    def test_automatic_run_still_deduplicates_completed_source(self, build_provider, acquire_source):
        test = self._group_test()
        prior = ResultAnalysisRun(
            group_test_id=test.id, source_kind='upload', source_reference=test.results_image_key,
            source_sha256='a' * 64, provider='openai', provider_model='test-model',
            schema_version=SCHEMA_VERSION, status='applied', max_attempts=3,
        )
        db.session.add(prior)
        db.session.commit()
        run = enqueue_analysis(test, 'upload', self.user.id, provider='openai')
        acquire_source.return_value = AnalysisDocument('image/png', b'png-bytes', 'a' * 64)
        build_provider.return_value.capabilities = ProviderCapabilities(True, ('image/png',))

        process_run(run)

        self.assertEqual(run.status, 'superseded')
        self.assertEqual(run.error_code, 'duplicate_source')
        build_provider.return_value.analyze.assert_not_called()


if __name__ == '__main__':
    unittest.main()
