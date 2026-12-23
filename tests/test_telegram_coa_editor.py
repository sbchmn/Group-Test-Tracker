"""Webhook coverage for the shared Telegram multi-certificate result card."""

import io
import unittest
from datetime import datetime
from unittest.mock import patch

from app import create_app, db
from app.models import NotificationConfig, PublicResult, ResultAnalysisFinding, ResultAnalysisRun, Tag, TelegramInteraction, User
from app.result_analysis.jobs import process_next_run
from app.result_analysis.types import AnalysisDocument, AnalysisExtraction, ProviderCapabilities
from app.result_attachments import active_attachments, add_attachment, certificate_report_context
from app.telegram_interactions import cleanup_due_interactions
from app.telegram_responses import process_next_response
from tests.test_result_analysis import extraction_payload, finding
from tests.telegram_fixtures import TelegramWorkflowClient, telegram_update


class TelegramCOAEditorTests(unittest.TestCase):
    def setUp(self):
        self.app = create_app({'TESTING': True, 'WTF_CSRF_ENABLED': False,
                               'SQLALCHEMY_DATABASE_URI': 'sqlite:///:memory:'})
        self.context = self.app.app_context()
        self.context.push()
        self.addCleanup(self.context.pop)
        db.create_all()
        self.addCleanup(db.drop_all)
        self.admin = User(username='admin', email='admin@example.test', password_hash='unused',
                          telegram_user_id='41', telegram_chat_id='41', is_admin=True)
        self.member = User(username='member', email='member@example.test', password_hash='unused',
                           telegram_user_id='42', telegram_chat_id='42')
        self.tag = Tag(name='Lab tests', normalized_name='lab tests')
        self.other_tag = Tag(name='Second lab', normalized_name='second lab')
        db.session.add_all([self.admin, self.member, self.tag, self.other_tag])
        settings = {
            'telegram_webhook_secret': 'secret', 'telegram_bot_username': 'OurBot',
            'telegram_bot_token': '900:fixture', 'builtin_submitcoa_enabled': 'true',
            'builtin_submitcoa_allow_non_private': 'true', 'builtin_submitcoa_allowed_chat_ids': '-1001',
            'builtin_submitcoa_allowed_thread_ids': '7', 'telegram_coa_review_chat_id': '-1002',
            'telegram_coa_review_thread_id': '8', 'result_analysis_openai_enabled': 'true',
            'result_analysis_openai_api_key': 'fixture', 'result_analysis_openai_model': 'test-model',
            'public_results_allow_anonymous': 'true',
        }
        db.session.add_all([NotificationConfig(key=key, value=value) for key, value in settings.items()])
        db.session.commit()
        self.app.test_client_class = TelegramWorkflowClient
        self.client = self.app.test_client()
        self.calls = []
        self.next_id = 100

        def api(method, payload, **_):
            self.calls.append((method, payload))
            self.next_id += 1
            if method == 'sendMessage':
                field = 'ephemeral_message_id' if payload.get('ephemeral_message_parameters') else 'message_id'
                return True, {'result': {field: self.next_id}}
            return True, {'result': True}

        def download(file_id, **_):
            stream = io.BytesIO(file_id.encode())
            stream.filename = file_id + '.pdf'
            return stream

        for override in (
            patch('app.notifications._telegram_api_post', side_effect=api),
            patch('app.telegram_coa_editor.download_telegram_photo', side_effect=download),
            patch('app.result_attachments.upload_result_image', side_effect=lambda file, _: 'files/' + file.filename),
            patch('app.result_attachments.delete_result_image', return_value=True),
        ):
            override.start()
            self.addCleanup(override.stop)

    def _webhook(self, key, value):
        response = self.client.post('/telegram/webhook', json=telegram_update({key: value}),
                                    headers={'X-Telegram-Bot-Api-Secret-Token': 'secret'})
        self.assertEqual(response.status_code, 200)
        db.session.expire_all()

    @staticmethod
    def _chat(chat):
        return {'id': chat, 'type': 'private' if chat > 0 else 'supergroup'}

    def message(self, uid, chat, *, thread=None, **parts):
        event = {'from': {'id': uid}, 'chat': self._chat(chat), 'message_id': self.next_id + 1000, **parts}
        if thread:
            event['message_thread_id'] = thread
        self._webhook('message', event)

    def callback(self, uid, chat, message_id, action, *, thread=None, ephemeral=False):
        field = 'ephemeral_message_id' if ephemeral else 'message_id'
        message = {'chat': self._chat(chat), field: int(message_id)}
        if thread:
            message['message_thread_id'] = thread
        self._webhook('callback_query', {'from': {'id': uid}, 'message': message, 'data': 'ce:' + action})

    def entry(self, uid, chat, action, *, thread=None):
        self.message(uid, chat, text='/submitcoa', thread=thread)
        prompt = TelegramInteraction.query.filter_by(kind='coa_prompt', chat_id=str(chat)).order_by(TelegramInteraction.id.desc()).first()
        self.callback(uid, chat, prompt.bot_message_id, action, thread=thread)
        return TelegramInteraction.query.filter_by(kind='coa_editor', chat_id=str(chat)).order_by(TelegramInteraction.id.desc()).first()

    def upload(self, editor, uid, file_id):
        chat, thread = int(editor.chat_id), editor.thread_id
        self.callback(uid, chat, editor.bot_message_id, 'upload', thread=int(thread) if thread else None,
                      ephemeral=editor.is_ephemeral)
        attachment = {'file_id': file_id, 'file_name': file_id + '.pdf', 'mime_type': 'application/pdf'}
        if editor.is_ephemeral:
            self.message(uid, chat, thread=int(thread), document=attachment,
                         ephemeral_message_id=self.next_id + 5000, message_id=0,
                         reply_to_message={'ephemeral_message_id': int(editor.context_json['input_prompt'])})
        else:
            self.message(uid, chat, document=attachment, reply_to_message={'message_id': int(editor.bot_message_id)})

    def finish_analysis(self, draft):
        runs = ResultAnalysisRun.query.filter_by(public_result_id=draft.id).order_by(ResultAnalysisRun.id).all()
        for index, run in enumerate(runs):
            run.status = 'needs_review'
            db.session.add(ResultAnalysisFinding(run=run, source_label='Purity', canonical_type='Purity',
                                                 reported_value=f'{99 - index}%', proposed_action='create',
                                                 evidence_text=f'Certificate {index + 1}, purity row', page_number=1, confidence=0.95))
        db.session.commit()
        return runs

    def choose_findings(self, editor, uid, runs):
        chat = int(editor.chat_id)
        kwargs = {'thread': int(editor.thread_id) if editor.thread_id else None, 'ephemeral': editor.is_ephemeral}
        for run in runs:
            self.callback(uid, chat, editor.bot_message_id, f'report:{run.attachment_id}:1', **kwargs)
            self.callback(uid, chat, editor.bot_message_id, f'evidence:{run.findings[0].id}', **kwargs)
            self.assertTrue(any('purity row' in payload.get('text', '') for _, payload in self.calls))
            self.callback(uid, chat, editor.bot_message_id, f'report:{run.attachment_id}:1', **kwargs)
            self.callback(uid, chat, editor.bot_message_id, f'finding:{run.findings[0].id}:1', **kwargs)

    def published_result(self):
        target = PublicResult(title='Public laboratory results', created_by=self.admin.id,
                              item_results=[{'name': 'Purity', 'result': '97%'}])
        target.tags = [self.tag]
        db.session.add(target)
        db.session.flush()
        add_attachment(target, 'files/original.pdf', 'original.pdf', self.admin.id, digest='original')
        db.session.commit()
        return target

    def test_admin_creates_new_result_with_two_certificates(self):
        editor = self.entry(41, 41, 'new')
        draft = PublicResult.query.one()
        self.callback(41, 41, editor.bot_message_id, 'name')
        self.message(41, 41, text='Two lab certificates', reply_to_message={'message_id': int(editor.bot_message_id)})
        self.upload(editor, 41, 'first')
        self.upload(editor, 41, 'second')
        self.assertEqual(len(active_attachments(draft)), 2)
        self.assertEqual(ResultAnalysisRun.query.filter_by(status='queued').count(), 2)
        self.callback(41, 41, editor.bot_message_id, 'publish')
        self.assertEqual(draft.publication_status, 'draft')
        runs = self.finish_analysis(draft)
        self.choose_findings(editor, 41, runs)
        self.callback(41, 41, editor.bot_message_id, 'publish')
        self.callback(41, 41, editor.bot_message_id, 'publish')
        self.assertEqual(draft.publication_status, 'published')
        self.assertEqual(draft.title, 'Two lab certificates')
        self.assertEqual(certificate_report_context(draft)['certificate_findings'],
                         {runs[0].attachment_id: {'Purity': '99%'}, runs[1].attachment_id: {'Purity': '98%'}})
        edits = [payload for method, payload in self.calls if method == 'editMessageText']
        self.assertTrue(all(str(payload['message_id']) == editor.bot_message_id for payload in edits))

    def test_group_update_private_inputs_nonadmin_review_and_replacement(self):
        target = self.published_result()
        untouched = add_attachment(target, 'files/retained.pdf', 'retained.pdf', self.admin.id)
        db.session.commit()
        editor = self.entry(42, -1001, 'pick', thread=7)
        self.assertTrue(editor.is_ephemeral)
        cb = lambda uid, action, thread=7: self.callback(uid, -1001, editor.bot_message_id, action,
                                                         thread=thread, ephemeral=True)
        cb(42, 'search')
        self.message(42, -1001, thread=7, text='laboratory', ephemeral_message_id=690, message_id=0)
        cb(42, f'choose:{target.id}')
        draft = PublicResult.query.filter_by(publication_status='draft').one()
        cb(41, 'tags:1')
        self.assertEqual(editor.context_json['view'], 'card')
        cb(42, 'tags:1', thread=9)
        self.assertEqual(editor.context_json['view'], 'card')
        cb(42, 'tags:1')
        cb(42, f'tag_set:{self.other_tag.id}:1')
        cb(42, 'card')
        self.upload(editor, 42, 'correction')
        self.upload(editor, 42, 'extra')
        self.assertEqual(self.client.get(f'/result-attachments/{active_attachments(draft)[0].id}').status_code, 404)
        self.assertEqual(target.tag_names(), self.tag.name)
        runs = self.finish_analysis(draft)
        self.choose_findings(editor, 42, runs)
        cb(42, 'publish')
        self.assertEqual(draft.publication_status, 'draft')
        cb(42, 'send')
        cb(42, 'send')
        self.assertEqual(draft.publication_status, 'coa_review')
        [[chat, thread, notice_id]] = draft.review_state_json['review_notices']
        self.assertEqual((chat, thread), ('-1002', '8'))
        self.callback(42, -1002, notice_id, f'review:{draft.id}', thread=8)
        self.assertEqual(TelegramInteraction.query.filter_by(kind='coa_editor', chat_id='-1002').count(), 0)
        self.callback(41, -1002, notice_id, f'review:{draft.id}', thread=8)
        review = TelegramInteraction.query.filter_by(kind='coa_editor', chat_id='-1002').one()
        review_cb = lambda action: self.callback(41, -1002, review.bot_message_id, action, thread=8, ephemeral=True)
        previous = active_attachments(target)[0]
        review_cb(f'replace:{runs[0].attachment_id}')
        review_cb(f'replace_set:{runs[0].attachment_id}:{previous.id}')
        review_cb('approve')
        review_cb('approve')
        self.assertEqual(draft.publication_status, 'merged')
        self.assertEqual(draft.review_state_json['published_id'], target.id)
        self.assertTrue(previous.removed_at)
        self.assertIn(untouched, active_attachments(target))
        self.assertEqual(target.results_image_key, 'files/correction.pdf')
        self.assertEqual({tag.id for tag in target.tags}, {self.tag.id, self.other_tag.id})
        self.assertEqual(target.item_results, [{'name': 'Purity', 'result': '97%'}])
        self.assertEqual(certificate_report_context(target)['certificate_findings'],
                         {runs[0].attachment_id: {'Purity': '99%'}, runs[1].attachment_id: {'Purity': '98%'}})
        self.assertFalse(any(payload.get('chat_id') == '42' for _, payload in self.calls))

    @patch('app.result_analysis.jobs.acquire_run_source')
    @patch('app.result_analysis.jobs.build_provider')
    def test_group_update_cleans_prompts_and_refreshes_open_certificate(self, build_provider, acquire_source):
        target = self.published_result()
        editor = self.entry(41, -1001, 'pick', thread=7)
        entry = db.session.get(TelegramInteraction, editor.context_json['entry'])
        self.assertIsNotNone(entry.closed_at)
        self.message(41, -1001, thread=7, text='https://lab.example/coa',
                     reply_to_message={'message_id': int(entry.bot_message_id)})
        self.assertEqual(PublicResult.query.count(), 1)
        self.callback(41, -1001, editor.bot_message_id, f'choose:{target.id}', thread=7, ephemeral=True)
        draft = PublicResult.query.filter_by(publication_status='draft').one()
        self.callback(41, -1001, editor.bot_message_id, 'upload', thread=7, ephemeral=True)
        input_prompt = int(editor.context_json['input_prompt'])
        self.message(41, -1001, thread=7, ephemeral_message_id=903, message_id=0,
                     document={'file_id': 'extra', 'file_name': 'extra.pdf'})
        run = draft.analysis_runs.one()
        self.assertEqual(run.status, 'queued')
        self.callback(41, -1001, editor.bot_message_id, f'report:{run.attachment_id}:1', thread=7, ephemeral=True)

        acquire_source.return_value = AnalysisDocument('application/pdf', b'fixture', 'a' * 64)
        provider = build_provider.return_value
        provider.capabilities = ProviderCapabilities(True, ('application/pdf',))
        provider.analyze.return_value = AnalysisExtraction(
            extraction_payload([finding('Purity', 'Purity', '99.4%')]), 'test-model',
        )
        self.assertEqual(process_next_run().status, 'needs_review')
        while process_next_response():
            pass
        edits = [payload for method, payload in self.calls if method == 'editEphemeralMessageText']
        self.assertIn('Findings ready', edits[-1]['text'])
        self.assertIn('Purity: 99.4%', str(edits[-1]['reply_markup']))

        TelegramInteraction.query.filter_by(kind='coa_cleanup').update({'next_attempt_at': datetime.utcnow()})
        db.session.commit()
        cleanup_due_interactions()
        self.assertTrue(any(method == 'deleteMessage' and str(payload['message_id']) == entry.bot_message_id
                            for method, payload in self.calls))
        self.assertTrue(any(method == 'deleteEphemeralMessage' and payload['ephemeral_message_id'] == input_prompt
                            for method, payload in self.calls))

    def test_stale_update_and_rejection_leave_public_result_intact(self):
        target = self.published_result()
        editor = self.entry(42, 42, 'pick')
        self.callback(42, 42, editor.bot_message_id, f'tag_page:{self.tag.id}:1')
        self.callback(42, 42, editor.bot_message_id, f'choose:{target.id}')
        draft = PublicResult.query.filter_by(publication_status='draft').one()
        self.upload(editor, 42, 'pending')
        self.finish_analysis(draft)
        self.callback(42, 42, editor.bot_message_id, 'send')
        [[_, _, notice]] = draft.review_state_json['review_notices']
        self.callback(41, -1002, notice, f'review:{draft.id}', thread=8)
        review = TelegramInteraction.query.filter_by(kind='coa_editor', chat_id='-1002').one()
        target.title = 'Edited on the web'
        db.session.commit()
        self.callback(41, -1002, review.bot_message_id, 'approve', thread=8, ephemeral=True)
        self.assertEqual(draft.publication_status, 'coa_review')
        self.assertEqual(len(active_attachments(target)), 1)
        self.callback(41, -1002, review.bot_message_id, 'reject', thread=8, ephemeral=True)
        self.callback(41, -1002, review.bot_message_id, 'reject_confirm', thread=8, ephemeral=True)
        self.assertEqual(draft.publication_status, 'rejected')
        self.assertEqual(active_attachments(draft), [])
        self.assertEqual(target.title, 'Edited on the web')

    def test_duplicate_upload_and_full_result_with_legacy_certificate(self):
        target = PublicResult(title='Full result', created_by=self.admin.id, results_image_key='files/legacy.pdf')
        target.tags = [self.tag]
        db.session.add(target)
        db.session.flush()
        for index in range(7):
            add_attachment(target, f'files/report-{index}.pdf', f'Report {index}', self.admin.id)
        db.session.commit()
        editor = self.entry(41, 41, 'pick')
        self.callback(41, 41, editor.bot_message_id, f'tag_page:{self.tag.id}:1')
        self.callback(41, 41, editor.bot_message_id, f'choose:{target.id}')
        draft = PublicResult.query.filter_by(publication_status='draft').one()
        self.upload(editor, 41, 'incoming')
        self.upload(editor, 41, 'incoming')
        [run] = self.finish_analysis(draft)
        self.callback(41, 41, editor.bot_message_id, 'publish')
        self.assertEqual(draft.publication_status, 'draft')
        self.assertEqual(target.results_image_key, 'files/legacy.pdf')
        self.callback(41, 41, editor.bot_message_id, f'replace:{run.attachment_id}')
        self.callback(41, 41, editor.bot_message_id, f'replace_set:{run.attachment_id}:0')
        self.callback(41, 41, editor.bot_message_id, 'publish')
        self.assertEqual(draft.publication_status, 'merged')
        self.assertEqual(target.results_image_key, 'files/incoming.pdf')
        self.assertEqual(len(active_attachments(target)), 8)
