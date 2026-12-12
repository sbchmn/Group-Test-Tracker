import unittest
from datetime import datetime, timedelta
from unittest.mock import patch

from app import create_app, db
from app.models import NotificationConfig, PublicResult, ResultAnalysisRun, TelegramInteraction, User
from app.telegram_interactions import cleanup_due_interactions, queue_message_cleanup
from app.telegram_result_review import handle_review_callback, handle_review_reply, notify_review_ready
from app.telegram_client import DeliveryOutcome

DELETED = DeliveryOutcome(True, 'delivered')
REJECTED = DeliveryOutcome(False, 'provider_rejected')


class TelegramReviewCleanupTests(unittest.TestCase):
    def setUp(self):
        self.app = create_app({'TESTING': True, 'WTF_CSRF_ENABLED': False, 'SQLALCHEMY_DATABASE_URI': 'sqlite:///:memory:'})
        self.context = self.app.app_context()
        self.context.push()
        db.create_all()
        self.admin = User(username='review-admin', email='review@example.com', password_hash='unused', is_admin=True)
        db.session.add(self.admin)
        db.session.commit()

    def tearDown(self):
        db.session.remove()
        db.drop_all()
        self.context.pop()

    def review(self, review_chat=None, named=True):
        if review_chat:
            db.session.add_all([NotificationConfig(key='telegram_coa_review_chat_id', value=review_chat),
                               NotificationConfig(key='telegram_coa_review_thread_id', value='8')])
        result = PublicResult(title='Pending COA review', results_link='https://example.com/coa.pdf',
                              item_results=[], created_by=self.admin.id, publication_status='needs_review',
                              submission_platform='telegram', submission_chat_id='-10042', submission_thread_id='7',
                              submission_message_id='10', review_state_json={'selected': {}, 'messages': [],
                              'submission_messages': ['1', '2', '11', '11']})
        db.session.add(result)
        db.session.flush()
        run = ResultAnalysisRun(public_result_id=result.id, source_kind='link', source_reference=result.results_link,
                                provider='openai', provider_model='test-model', status='needs_review')
        db.session.add(run)
        db.session.commit()
        thread = 8 if review_chat else 7
        chat = review_chat or '-10042'
        with patch('app.telegram_result_review.send_telegram_interactive_message', side_effect=['20', '21']), \
                patch('app.telegram_result_review.edit_telegram_message', return_value=True):
            self.assertTrue(notify_review_ready(run))
            if named:
                self.assertTrue(handle_review_callback(self.admin, chat, thread, f'ra:n:{run.id}')[0])
                self.assertTrue(handle_review_reply(self.admin, chat, thread, {
                    'message_id': 30, 'text': 'Named COA', 'reply_to_message': {'message_id': 21}}))
        return result, run, chat, thread

    def test_approve_and_reject_delete_identical_messages_and_retain_completed_card(self):
        for action, status in [('a', 'published'), ('r', 'rejected')]:
            with self.subTest(action=action):
                result, run, chat, thread = self.review()
                with patch('app.telegram_result_review.delete_telegram_message_outcome', return_value=DELETED) as delete, \
                        patch('app.telegram_result_review.edit_telegram_message', return_value=True) as edit:
                    self.assertTrue(handle_review_callback(self.admin, chat, thread, f'ra:{action}:{run.id}')[0])
                deleted = {(str(call.args[0]), str(call.args[1])) for call in delete.call_args_list}
                self.assertEqual(deleted, {(chat, value) for value in ['1', '2', '10', '11', '21', '30']})
                self.assertEqual(delete.call_count, 6)
                self.assertNotIn((chat, '20'), deleted)
                self.assertEqual(result.publication_status, status)
                self.assertIn('Review Complete', edit.call_args.args[2])
                self.assertEqual(TelegramInteraction.query.filter_by(kind='coa_cleanup').count(), 0)

    def test_rejection_deletes_title_reply_in_review_chat_and_command_in_submission_chat(self):
        result, run, chat, thread = self.review('-10099')
        with patch('app.telegram_result_review.delete_telegram_message_outcome', return_value=DELETED) as delete, \
                patch('app.telegram_result_review.edit_telegram_message', return_value=True):
            self.assertTrue(handle_review_callback(self.admin, chat, thread, f'ra:r:{run.id}')[0])
        deleted = {(str(call.args[0]), str(call.args[1])) for call in delete.call_args_list}
        self.assertIn(('-10042', '1'), deleted)
        self.assertIn(('-10042', '10'), deleted)
        self.assertIn(('-10099', '21'), deleted)
        self.assertIn(('-10099', '30'), deleted)
        self.assertNotIn(('-10099', '20'), deleted)

    def test_reject_without_setting_title_still_cleans_submission(self):
        result, run, chat, thread = self.review(named=False)
        with patch('app.telegram_result_review.delete_telegram_message_outcome', return_value=DELETED) as delete, \
                patch('app.telegram_result_review.edit_telegram_message', return_value=True):
            self.assertTrue(handle_review_callback(self.admin, chat, thread, f'ra:r:{run.id}')[0])
        self.assertTrue(any(call.args == (chat, '10') for call in delete.call_args_list))
        self.assertEqual(result.publication_status, 'rejected')

    def test_changed_review_settings_do_not_redirect_cleanup_to_wrong_chat(self):
        result, run, chat, thread = self.review('-10099')
        NotificationConfig.query.filter_by(key='telegram_coa_review_chat_id').one().value = '-10088'
        db.session.commit()
        with patch('app.telegram_result_review.delete_telegram_message_outcome', return_value=DELETED) as delete, \
                patch('app.telegram_result_review.edit_telegram_message', return_value=True):
            self.assertTrue(handle_review_callback(self.admin, chat, thread, f'ra:r:{run.id}')[0])
        self.assertTrue(any(call.args == ('-10099', '30') for call in delete.call_args_list))
        self.assertFalse(any(call.args[0] == '-10088' for call in delete.call_args_list))

    def test_reject_queues_only_failed_deletions_and_existing_cleanup_loop_retries(self):
        result, run, chat, thread = self.review()
        with patch('app.telegram_result_review.delete_telegram_message_outcome',
                   side_effect=lambda _, mid: REJECTED if mid in {'1', '30'} else DELETED), \
                patch('app.telegram_result_review.edit_telegram_message', return_value=True):
            self.assertTrue(handle_review_callback(self.admin, chat, thread, f'ra:r:{run.id}')[0])
        jobs = TelegramInteraction.query.filter_by(kind='coa_cleanup').all()
        self.assertEqual({job.bot_message_id for job in jobs}, {'1', '30'})
        self.assertEqual(result.publication_status, 'rejected')
        self.assertEqual(cleanup_due_interactions(), 0)
        for job in jobs:
            job.next_attempt_at = datetime.utcnow() - timedelta(seconds=1)
        db.session.commit()
        with patch('app.telegram_interactions.delete_telegram_message_outcome',
                   return_value=DeliveryOutcome(True, 'delivered')) as delete:
            self.assertEqual(cleanup_due_interactions(), 2)
        self.assertEqual(delete.call_count, 2)
        self.assertTrue(all(job.cleanup_complete and job.menu_deleted for job in jobs))

    def test_cleanup_failure_does_not_prevent_other_deletions_or_review_completion(self):
        result, run, chat, thread = self.review()
        def remove(_, message_id):
            if message_id == '1':
                return DeliveryOutcome(False, 'uncertain')
            return DELETED
        with patch('app.telegram_result_review.delete_telegram_message_outcome', side_effect=remove) as delete, \
                patch('app.telegram_result_review.edit_telegram_message', return_value=True) as edit:
            self.assertTrue(handle_review_callback(self.admin, chat, thread, f'ra:r:{run.id}')[0])
        self.assertEqual(delete.call_count, 6)
        self.assertTrue(edit.called)
        self.assertEqual(TelegramInteraction.query.filter_by(kind='coa_cleanup').one().bot_message_id, '1')

    def test_rejection_queues_file_deletion_and_still_cleans_messages(self):
        from app.models import ResultFileDeletion
        result, run, chat, thread = self.review()
        result.results_image_key = 'original.pdf'
        result.review_state_json = dict(result.review_state_json, draft_results_image_key='replacement.pdf')
        db.session.commit()
        with patch('app.telegram_result_review.delete_telegram_message_outcome', return_value=DELETED) as delete, \
                patch('app.telegram_result_review.edit_telegram_message', return_value=True):
            self.assertTrue(handle_review_callback(self.admin, chat, thread, f'ra:r:{run.id}')[0])
        self.assertTrue(any(call.args == (chat, '30') for call in delete.call_args_list))
        self.assertEqual(result.publication_status, 'rejected')
        self.assertEqual(ResultFileDeletion.query.one().storage_key, 'replacement.pdf')

    def test_review_cleanup_retries_are_deduplicated_and_bounded(self):
        queue_message_cleanup('-10042', '10', outcome=REJECTED)
        queue_message_cleanup('-10042', '10', outcome=REJECTED)
        job = TelegramInteraction.query.filter_by(kind='coa_cleanup').one()
        with patch('app.telegram_interactions.delete_telegram_message_outcome',
                   return_value=DeliveryOutcome(False, 'provider_rejected')):
            for _ in range(4):
                job.next_attempt_at = datetime.utcnow() - timedelta(seconds=1)
                db.session.commit()
                cleanup_due_interactions()
        self.assertEqual(job.cleanup_attempts, 5)
        self.assertTrue(job.cleanup_complete)
        self.assertFalse(job.menu_deleted)
        self.assertEqual(cleanup_due_interactions(), 0)


if __name__ == '__main__':
    unittest.main()
