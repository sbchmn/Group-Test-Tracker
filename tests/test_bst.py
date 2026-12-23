import io
import re
import unittest
from datetime import datetime, timedelta
from unittest.mock import patch

from PIL import Image

from app import create_app, db
from app.models import (BSTGroup, BSTTopic, BSTVendor, BSTEvent, BSTNotice, BSTMessage, User, NotificationConfig, TelegramDelivery,
                        GroupTest, Participation, ResultAnalysisRun)
from app import bst_service as bst
from app.bst_moderation import moderate, maintain_messages
from app.telegram_client import DeliveryOutcome
from tests.telegram_fixtures import TelegramWorkflowClient


DATA = {'vendor_name': 'Vendor One', 'email': 'vendor@example.com', 'guarantees': 'Replacement for damaged goods.',
        'dispute_contact': '@vendor_support', 'dispute_process': 'Contact support within 14 days.'}
DELETED = DeliveryOutcome(True, 'delivered')


class BSTTests(unittest.TestCase):
    def setUp(self):
        self.app = create_app({'TESTING': True, 'WTF_CSRF_ENABLED': False, 'SQLALCHEMY_DATABASE_URI': 'sqlite:///:memory:'})
        self.context = self.app.app_context()
        self.context.push()
        db.create_all()
        self.admin = User(username='bst-admin', email='admin@example.com', password_hash='unused',
                          is_admin=True, telegram_user_id='99', telegram_chat_id='99', notification_channel='discord', discord_user_id='199')
        db.session.add(self.admin)
        db.session.add_all([NotificationConfig(key='telegram_webhook_secret', value='secret'),
                           NotificationConfig(key='telegram_bot_username', value='OurBot')])
        self.topic = BSTTopic(group=BSTGroup(chat_id='-1001'), chat_id='-1001', thread_id=7, name='Vendor listings', code='code', enabled=True,
                              options={key: default for key, (_, default) in bst.OPTIONS.items()})
        db.session.add(self.topic)
        db.session.commit()
        self.app.test_client_class = TelegramWorkflowClient
        self.client = self.app.test_client()
        self.calls = []
        self.next_id = 500
        self.group_admins = {'7'}

        def api(method, payload, *, personal=False, require_private_interaction=False, settings=None):
            self.calls.append((method, payload))
            if method == 'getMe':
                return True, {'result': {'id': 900, 'username': 'OurBot'}}
            if method == 'getChatMember':
                uid = str(payload['user_id'])
                admin = (uid in self.group_admins and str(payload['chat_id']) == '-1001') or uid == '900'
                return True, {'result': {'status': 'administrator' if admin else 'member',
                                         'can_delete_messages': admin, 'user': {'id': int(uid), 'is_bot': uid == '900'}}}
            if method == 'getChatAdministrators':
                return True, {'result': [{'user': {'id': int(uid)}, 'status': 'administrator'} for uid in self.group_admins]}
            if method == 'sendMessage':
                self.next_id += 1
                return True, {'result': {'message_id': self.next_id}}
            return True, {'result': True}

        self.patches = [patch('app.bst_service._telegram_api_post', side_effect=api),
                        patch('app.bst_bot._telegram_api_post', side_effect=api),
                        patch('app.notifications._telegram_api_post', side_effect=api),
                        patch('app.bst_service.send_notification_message', return_value='accepted'),
                        patch('app.bst_service.send_mailjet_message', return_value=True),
                        patch('app.bst_moderation.delete_telegram_message_outcome', return_value=DELETED)]
        for item in self.patches:
            item.start()

    def tearDown(self):
        for item in reversed(self.patches):
            item.stop()
        db.session.remove()
        db.drop_all()
        self.context.pop()

    def vendor(self, uid='42', approved=False):
        vendor = bst.get_vendor(self.topic, uid)
        vendor.draft = dict(DATA)
        db.session.commit()
        bst.submit(vendor, vendor.version)
        if approved:
            bst.decide(vendor, 'approve', vendor.version, uid='7')
        return vendor

    def post(self, message=None, callback=None, edited=False, update_id=None):
        payload = {'callback_query': callback} if callback else {'edited_message' if edited else 'message': message}
        if update_id is not None:
            payload['update_id'] = update_id
        from tests.telegram_fixtures import telegram_update
        response = self.client.post('/telegram/webhook', json=telegram_update(payload),
                                    headers={'X-Telegram-Bot-Api-Secret-Token': 'secret'})
        self.assertEqual(response.status_code, 200)
        return response

    def dm(self, text, uid=42):
        return self.post({'message_id': self.next_id + 1, 'chat': {'id': uid, 'type': 'private'}, 'from': {'id': uid}, 'text': text})

    def callback(self, data, uid=42):
        return self.post(callback={'id': 'callback', 'from': {'id': uid}, 'data': 'bs:' + data,
                                  'message': {'message_id': 400, 'chat': {'id': uid, 'type': 'private'}}})

    def listing(self, uid=42, **values):
        message = {'message_id': 100, 'chat': {'id': -1001, 'type': 'supergroup'}, 'from': {'id': uid},
                   'message_thread_id': 7, 'text': 'A listing'}
        message.update(values)
        return message

    def login(self):
        self.admin.set_password('secret')
        db.session.commit()
        self.client.post('/login', data={'username': 'bst-admin', 'password': 'secret'})

    def test_unlinked_applicant_can_complete_and_submit_in_dm(self):
        self.dm('/start bst_code')
        for value in DATA.values():
            self.dm(value)
        vendor = BSTVendor.query.one()
        self.assertEqual(vendor.draft, DATA)
        self.assertEqual(User.query.filter_by(telegram_user_id='42').count(), 0)
        self.callback(f'submit:{vendor.id}:{vendor.version}')
        self.assertEqual(vendor.status, 'pending')
        self.assertEqual(BSTNotice.query.filter_by(recipient=f'gtm:{self.admin.id}').count(), 1)

    def test_deferred_onboarding_pins_only_the_confirmed_card(self):
        from app.telegram_responses import process_next_response

        db.session.add(NotificationConfig(key='telegram_bot_token', value='900:fixture'))
        db.session.commit()
        with patch('app.notifications._telegram_api_post', side_effect=[
                (False, {'error': 'flood_control', 'retry_after': 10}), (True, {'result': True}),
        ]):
            self.callback(f'pin:{self.topic.id}', uid=99)
        job = TelegramDelivery.query.filter_by(provider='response', state='pending').one()
        self.assertEqual(BSTEvent.query.filter_by(action='onboarding').count(), 0)
        job.available_at = datetime.utcnow()
        db.session.commit()
        with patch('app.notifications._telegram_api_post', side_effect=[
                (True, {'result': {'message_id': 740, 'chat': {'id': -1001}}}),
                (True, {'result': True}),
        ]) as api:
            self.assertTrue(process_next_response())
            event = BSTEvent.query.filter_by(action='onboarding').one()
            self.assertEqual(event.details, {'message_id': '740', 'pinned': False})
            self.assertTrue(process_next_response())
            self.assertEqual(event.details, {'message_id': '740', 'pinned': True})
        self.assertEqual([call.args[0] for call in api.call_args_list], ['sendMessage', 'pinChatMessage'])
        self.assertEqual(api.call_args.args[1]['message_id'], 740)

    def test_reopening_link_resumes_draft_and_does_not_duplicate_pending(self):
        self.dm('/start bst_code')
        self.dm('My vendor')
        self.dm('/start bst_code')
        self.assertEqual(BSTVendor.query.count(), 1)
        self.assertIn('email', self.calls[-1][1]['text'].lower())
        vendor = BSTVendor.query.one()
        vendor.draft = DATA
        db.session.commit()
        bst.submit(vendor, vendor.version)
        self.dm('/start bst_code')
        self.assertEqual(BSTVendor.query.count(), 1)
        self.assertEqual(vendor.status, 'pending')

    def test_applicant_cannot_read_or_edit_another_application(self):
        vendor = self.vendor()
        self.callback(f'self:{vendor.id}', uid=43)
        self.assertIn('not available', self.calls[-1][1]['text'])
        self.callback(f'edit:{vendor.id}:email', uid=43)
        self.assertIn('not available', self.calls[-1][1]['text'])

    def test_group_admin_without_gtm_link_can_review_and_configure(self):
        vendor = self.vendor()
        self.callback(f'decide:{vendor.id}:approve:{vendor.version}', uid=7)
        self.assertFalse(vendor.is_approved)
        self.callback(f"reviewconfirm:{vendor.id}:{bst.conversation('7')['token']}", uid=7)
        self.assertTrue(vendor.is_approved)
        self.assertEqual(User.query.filter_by(telegram_user_id='7').count(), 0)
        self.callback(f'toggle:{self.topic.id}:allow_links:{self.topic.version}', uid=7)
        self.assertTrue(bst.options(self.topic)['allow_links'])

    def test_linked_gtm_admin_is_authorized_without_group_admin_role(self):
        vendor = self.vendor()
        bst.decide(vendor, 'approve', vendor.version, uid='99')
        self.assertTrue(vendor.is_approved)

    def test_non_admin_cannot_manage_or_change_topic(self):
        vendor = self.vendor()
        with self.assertRaises(bst.BSTError):
            bst.decide(vendor, 'approve', vendor.version, uid='42')
        self.callback(f'toggle:{self.topic.id}:allow_links:{self.topic.version}')
        self.assertFalse(bst.options(self.topic)['allow_links'])

    def test_removed_group_admin_loses_review_authority(self):
        vendor = self.vendor()
        self.assertTrue(bst.can_manage('7', self.topic.chat_id))
        self.group_admins.clear()
        with self.assertRaises(bst.BSTError):
            bst.decide(vendor, 'approve', vendor.version, uid='7')

    def test_reasons_required_and_stale_decision_cannot_duplicate_notices(self):
        vendor = self.vendor()
        version = vendor.version
        with self.assertRaises(bst.BSTError):
            bst.decide(vendor, 'deny', version, '', uid='7')
        bst.decide(vendor, 'approve', version, uid='7')
        count = BSTNotice.query.count()
        with self.assertRaises(bst.BSTError):
            bst.decide(vendor, 'deny', version, 'No', uid='7')
        self.assertEqual(BSTNotice.query.count(), count)

    def test_changes_and_denial_allow_reapplication_revocation_requires_restore(self):
        vendor = self.vendor()
        bst.decide(vendor, 'changes', vendor.version, 'Explain your guarantee.', uid='7')
        self.assertEqual(vendor.status, 'changes')
        bst.save_answer(vendor, 'guarantees', 'Replacement or refund.', vendor.version)
        bst.submit(vendor, vendor.version)
        bst.decide(vendor, 'deny', vendor.version, 'Insufficient terms.', uid='7')
        bst.save_answer(vendor, 'guarantees', 'Replacement, refund, and support.', vendor.version)
        bst.submit(vendor, vendor.version)
        bst.decide(vendor, 'approve', vendor.version, uid='7')
        bst.decide(vendor, 'revoke', vendor.version, 'Terms violated.', uid='7')
        with self.assertRaises(bst.BSTError):
            bst.submit(vendor, vendor.version)
        with self.assertRaises(bst.BSTError):
            bst.save_answer(vendor, 'vendor_name', 'New name', vendor.version)
        bst.decide(vendor, 'restore', vendor.version, 'Dispute resolved.', uid='7')
        self.assertTrue(bst.eligible(vendor))

    def test_profile_changes_do_not_replace_approved_information_until_reviewed(self):
        vendor = self.vendor(approved=True)
        bst.save_answer(vendor, 'guarantees', 'New guarantee.', vendor.version)
        self.assertTrue(bst.eligible(vendor))
        bst.submit(vendor, vendor.version)
        self.assertEqual(vendor.approved['guarantees'], DATA['guarantees'])
        bst.decide(vendor, 'deny', vendor.version, 'Keep original guarantee.', uid='7')
        self.assertTrue(bst.eligible(vendor))
        bst.submit(vendor, vendor.version)
        bst.decide(vendor, 'approve', vendor.version, uid='7')
        self.assertEqual(vendor.approved['guarantees'], 'New guarantee.')

    def test_preapproval_is_available_without_an_application_or_gtm_account(self):
        vendor = bst.preapprove(self.topic, '42', DATA, uid='7')
        self.assertTrue(bst.eligible(vendor))
        self.assertEqual(vendor.approved['vendor_name'], DATA['vendor_name'])
        with self.assertRaises(bst.BSTError):
            bst.preapprove(self.topic, '42', DATA, uid='7')

    def test_email_verification_required_for_submission_and_admin_created_posting(self):
        from app import bst_applications as applications

        self.topic.options = dict(self.topic.options, verify_email=True)
        db.session.commit()
        questions = '\n'.join(f'{key} | required | {label}' for key, label in bst.FIELDS.items())
        applications.configure(self.topic, questions, '', True, self.topic.group.application_revision, uid='7')
        vendor = bst.preapprove(self.topic, '42', DATA, uid='7')
        self.assertFalse(bst.eligible(vendor))
        with patch('app.bst_service.send_mailjet_message', return_value=True) as mail:
            bst.send_verification(vendor)
            code = re.search(r'code is (\d{6})', mail.call_args.args[2]).group(1)
        self.assertNotIn(code, str(vendor.verification))
        with self.assertRaises(bst.BSTError):
            bst.send_verification(vendor)
        bst.verify_email(vendor, code)
        self.assertTrue(bst.eligible(vendor))
        bst.save_answer(vendor, 'email', 'other@example.com', vendor.version)
        with self.assertRaises(bst.BSTError):
            bst.submit(vendor, vendor.version)
        self.assertTrue(bst.eligible(vendor))

    def test_verification_attempt_budget_expiration_and_changed_email(self):
        vendor = bst.get_vendor(self.topic, '42')
        vendor.draft = DATA
        db.session.commit()
        bst.send_verification(vendor)
        for _ in range(5):
            with self.assertRaises(bst.BSTError):
                bst.verify_email(vendor, 'invalid')
        self.assertEqual(vendor.verification['attempts'], 5)
        with self.assertRaises(bst.BSTError):
            bst.verify_email(vendor, '000000')
        vendor.verification = dict(vendor.verification, expires=(datetime.utcnow() - timedelta(minutes=1)).isoformat())
        db.session.commit()
        with self.assertRaises(bst.BSTError):
            bst.verify_email(vendor, '000000')

    def test_admin_notifications_use_configured_channels_and_skip_unlinked_admins(self):
        db.session.add(User(username='unlinked-admin', email='unlinked@example.com', password_hash='unused', is_admin=True))
        db.session.commit()
        vendor = self.vendor()
        self.assertEqual([n.recipient for n in BSTNotice.query.all()], [f'gtm:{self.admin.id}'])
        with patch('app.bst_service.send_notification_message', return_value='queued') as deliver:
            bst.deliver_notices()
        self.assertEqual(deliver.call_args.args[1], 'discord')
        self.assertEqual(deliver.call_args.kwargs['discord_event_key'], f'bst-notice:{BSTNotice.query.one().id}')
        self.assertTrue(BSTNotice.query.one().complete)

    def test_every_unapproved_sender_is_removed_in_exact_topic_only(self):
        with patch('app.bst_moderation.delete_telegram_message_outcome', return_value=DELETED) as delete:
            self.assertTrue(moderate(self.listing(uid=7)))
            delete.assert_called_once_with('-1001', 100)
            self.assertFalse(moderate(self.listing(message_thread_id=8)))
            self.assertFalse(moderate(self.listing(chat={'id': -1002, 'type': 'supergroup'})))
        self.assertEqual(BSTEvent.query.filter_by(action='reminder').count(), 1)

    def test_approved_vendor_posts_compliant_content_without_account_link(self):
        self.vendor(approved=True)
        with patch('app.bst_moderation.delete_telegram_message_outcome') as delete:
            self.assertTrue(moderate(self.listing()))
            moderate(self.listing(text=None, photo=[{'file_id': 'photo'}], caption='A listing'))
        delete.assert_not_called()

    def test_links_other_media_captions_text_image_requirements_and_forwards(self):
        self.vendor(approved=True)
        cases = [({'text': 'https://example.com'}, {}), ({'video': {'file_id': 'v'}}, {}),
                 ({'text': 'View', 'entities': [{'type': 'text_link', 'url': 'https://example.com'}]}, {}),
                 ({'text': None, 'photo': [{'file_id': 'p'}], 'caption': 'caption'}, {'allow_captions': False}),
                 ({'text': 'Text only'}, {'require_image': True}),
                 ({'forward_origin': {'type': 'user'}}, {})]
        for message_id, (message, override) in enumerate(cases, 100):
            with self.subTest(message=message, override=override):
                self.topic.options = {key: default for key, (_, default) in bst.OPTIONS.items()} | override
                db.session.commit()
                with patch('app.bst_moderation.delete_telegram_message_outcome', return_value=DELETED) as delete:
                    moderate(self.listing(message_id=message_id, **message))
                    self.assertTrue(delete.called)

    def test_image_document_checks_actual_bytes(self):
        self.vendor(approved=True)
        self.topic.options = dict(self.topic.options, allow_documents=True)
        db.session.commit()
        image = io.BytesIO()
        Image.new('RGB', (2, 2)).save(image, format='PNG')
        for raw, allowed in [(image.getvalue(), True), (b'not an image', False)]:
            with patch('app.bst_moderation.download_telegram_photo', return_value=io.BytesIO(raw)), \
                    patch('app.bst_moderation.delete_telegram_message_outcome', return_value=DELETED) as delete:
                moderate(self.listing(text=None, document={'file_id': 'doc', 'mime_type': 'image/png'}))
                self.assertEqual(delete.called, not allowed)

    def test_albums_evaluate_caption_across_fragments_and_edits(self):
        self.vendor(approved=True)
        self.topic.options = dict(self.topic.options, require_caption=True)
        db.session.commit()
        for mid, caption in [(100, 'Album caption'), (101, '')]:
            moderate(self.listing(message_id=mid, text=None, photo=[{'file_id': 'p'}], media_group_id='album', caption=caption))
        BSTMessage.query.update({'due_at': datetime.utcnow() - timedelta(seconds=1)})
        db.session.commit()
        maintain_messages()
        self.assertEqual(BSTMessage.query.filter_by(action='album_ok').count(), 2)
        moderate(self.listing(message_id=100, text=None, photo=[{'file_id': 'p'}], media_group_id='album', caption=''))
        BSTMessage.query.update({'due_at': datetime.utcnow() - timedelta(seconds=1)})
        db.session.commit()
        maintain_messages()
        self.assertEqual(BSTMessage.query.filter_by(action='delete').count(), 2)
        with patch('app.bst_moderation.delete_telegram_message_outcome', return_value=DELETED) as delete:
            maintain_messages()
        self.assertEqual(delete.call_count, 2)

    def test_edited_message_is_moderated_without_replaying_commands(self):
        self.vendor(approved=True)
        with patch('app.bst_moderation.delete_telegram_message_outcome', return_value=DELETED) as delete, \
                patch('app.routes._submit_telegram_coa') as submit:
            self.post(self.listing(text='/submitcoa https://example.com/coa.pdf'), edited=True)
        delete.assert_called_once()
        submit.assert_not_called()

    def test_edits_reserve_once_and_cannot_revive_a_rejected_listing(self):
        from app import bst_cooldowns as cooldowns
        from app.models import BSTPosting

        seller = self.vendor(approved=True)
        self.topic.options = dict(self.topic.options, image_listings_only=True)
        db.session.commit()
        cooldowns.configure(self.topic, None, 'Daily', 60, 1, uid='7')
        moderate(self.listing(message_id=104))
        self.assertEqual(BSTPosting.query.count(), 0)
        photo = [{'file_id': 'photo'}]
        moderate(self.listing(message_id=104, photo=photo, text=None), edited=True)
        moderate(self.listing(message_id=104, photo=photo, text=None), edited=True)
        self.assertEqual(BSTPosting.query.filter_by(accepted=True).count(), 1)
        preview = cooldowns.posting_eligibility(self.topic, seller)
        self.assertEqual(preview.remaining, 0)
        self.assertIsNotNone(preview.next_at)
        self.assertEqual(BSTPosting.query.count(), 1)
        with patch('app.bst_moderation.delete_telegram_message_outcome', return_value=DELETED) as delete:
            moderate(self.listing(message_id=105, photo=photo, text=None), edited=True)
            delete.assert_called_once()
        self.assertEqual(BSTPosting.query.filter_by(accepted=False).count(), 1)
        cooldowns.change_seller_allowance(seller, self.topic.cooldown_pool_id, 'reset', 'Test reset.',
                                          None, None, None, uid='7')
        moderate(self.listing(message_id=105, photo=photo, text=None), edited=True)
        self.assertEqual(BSTPosting.query.filter_by(accepted=True).count(), 1)

    def test_ordinary_group_and_general_only_match_their_configured_location(self):
        ordinary = bst.save_topic('-1001', 0, 'Ordinary', {}, True, uid='7')
        general = bst.save_topic('-1001', 1, 'General', {}, True, uid='7')
        chat = {'id': -1001, 'type': 'supergroup', 'is_forum': True}
        self.assertEqual(bst.topic_for_message({'chat': chat}), general)
        self.assertIsNone(bst.topic_for_message({'chat': chat, 'message_thread_id': 4242}))
        self.assertEqual(bst.topic_for_message({'chat': dict(chat, is_forum=False)}), ordinary)
        self.assertIsNone(bst.outgoing_thread(general))
        self.assertIsNone(bst.outgoing_thread(ordinary))

    def test_telegram_setup_resumes_draft_and_requires_current_authority_to_activate(self):
        self.dm('/bstsetup -1001 9', uid=7)
        topic = BSTTopic.query.filter_by(thread_id=9).one()
        self.assertFalse(topic.enabled)
        self.dm('/bstsetup -1001 9', uid=7)
        self.assertEqual(BSTTopic.query.filter_by(thread_id=9).count(), 1)
        version = topic.version
        self.group_admins.clear()
        self.callback(f'activate:{topic.id}:{version}', uid=7)
        self.assertFalse(topic.enabled)
        self.group_admins.add('7')
        self.callback(f'activate:{topic.id}:{version}', uid=7)
        self.assertTrue(topic.enabled)

    def test_old_application_link_cannot_create_a_seller_for_a_former_member(self):
        result = True, {'result': {'status': 'left', 'user': {'id': 42, 'is_bot': False}}}
        with patch('app.bst_service._telegram_api_post', return_value=result):
            self.dm('/start bst_code')
        self.assertIsNone(BSTVendor.query.filter_by(telegram_user_id='42').first())

    def test_application_review_keeps_submitted_definition_and_rules_revision(self):
        from app import bst_applications as applications

        applications.configure(self.topic, 'vendor_name | required | Name\nservice | required | Service',
                               'Follow the group rules.', False, 1, uid='7')
        seller = bst.get_vendor(self.topic, '42')
        bst.save_answer(seller, 'vendor_name', 'Vendor', seller.version)
        bst.save_answer(seller, 'service', 'Repairs', seller.version)
        with self.assertRaisesRegex(bst.BSTError, 'acknowledge'):
            bst.submit(seller, seller.version)
        bst.acknowledge_rules(seller, 2, seller.version)
        bst.submit(seller, seller.version)
        applications.configure(self.topic, 'vendor_name | required | Name\nnew | required | New Question',
                               'Updated rules.', False, 2, uid='7')
        bst.decide(seller, 'approve', seller.version, uid='7')
        self.assertEqual(seller.approved['service'], 'Repairs')
        self.assertEqual(seller.application_revision, 2)

    def test_granular_reviewer_and_auditor_cannot_suspend_and_decision_is_attributed(self):
        seller = self.vendor()
        bst.set_delegate(self.topic, '43', ['reviewer'], uid='7')
        bst.set_delegate(self.topic, '44', ['auditor'], uid='7')
        with self.assertRaises(bst.BSTError):
            bst.decide(seller, 'approve', seller.version, uid='44')
        bst.decide(seller, 'approve', seller.version, uid='43')
        decision = BSTEvent.query.filter_by(vendor_id=seller.id, action='approve').one()
        self.assertEqual(decision.details['authorization_source'], 'delegated')
        self.assertEqual(decision.details['group_id'], seller.group_id)
        with self.assertRaises(bst.BSTError):
            bst.decide(seller, 'suspend', seller.version, 'Unauthorized.', uid='43')

    def test_database_rejects_cross_group_posting_ownership(self):
        from sqlalchemy.exc import IntegrityError
        from app.models import BSTPosting

        seller = self.vendor(approved=True)
        other = bst.save_topic('-1002', 7, 'Other group', {}, True, uid='99')
        seller_id, other_group_id, other_topic_id = seller.id, other.group_id, other.id
        db.session.remove()
        with db.engine.connect() as conn:
            conn.exec_driver_sql('PRAGMA foreign_keys = ON')
            with self.assertRaises(IntegrityError):
                conn.execute(BSTPosting.__table__.insert().values(
                    group_id=other_group_id, topic_id=other_topic_id, vendor_id=seller_id,
                    listing_key='cross-group', posted_at=datetime.utcnow(), accepted=True,
                ))
            conn.rollback()
            conn.exec_driver_sql('PRAGMA foreign_keys = OFF')

    def test_lifting_one_suspension_preserves_the_other_and_prior_reputation(self):
        seller = self.vendor(approved=True)
        bst.decide(seller, 'suspend', seller.version, 'First restriction.', uid='7', suspension_hours=2)
        bst.decide(seller, 'suspend', seller.version, 'Second restriction.', uid='7')
        first, second = bst.active_suspensions(seller).all()
        bst.decide(seller, 'reinstate', seller.version, 'First restriction reviewed.', uid='7', suspension_id=first.id)
        self.assertFalse(bst.eligible(seller))
        self.assertTrue(seller.is_approved)
        bst.decide(seller, 'reinstate', seller.version, 'Second restriction reviewed.', uid='7', suspension_id=second.id)
        self.assertTrue(bst.eligible(seller))

    def test_observed_membership_resets_on_leave_and_applies_only_to_vouches(self):
        from app import bst_reputation as reputation
        from datetime import timezone

        seller = self.vendor(approved=True)
        reputation.configure(self.topic, '0 | Starter | |', False, observed_days=2, allow_unknown=False, uid='7')
        def member_update(status, days):
            moment = datetime.now(timezone.utc) - timedelta(days=days)
            reputation.observe_member({'chat': {'id': -1001, 'type': 'supergroup'}, 'date': int(moment.timestamp()),
                                       'new_chat_member': {'status': status, 'user': {'id': 43, 'is_bot': False}}})
        response = True, {'result': {'status': 'member', 'user': {'id': 43, 'is_bot': False}}}
        with patch('app.bst_service._telegram_api_post', return_value=response):
            with self.assertRaisesRegex(bst.BSTError, 'no observed'):
                reputation.require_vouch_eligibility(seller, '43')
            member_update('member', 5)
            reputation.require_vouch_eligibility(seller, '43')
            member_update('left', 4)
            member_update('member', 1)
            with self.assertRaisesRegex(bst.BSTError, '2 days'):
                reputation.require_vouch_eligibility(seller, '43')

    def test_private_report_information_and_resolution_require_the_correct_actor(self):
        from app import bst_seller_moderation as moderation
        from app.models import BSTSellerReport

        seller = self.vendor(approved=True)
        original = bst._telegram_api_post
        def telegram(method, payload, **kwargs):
            if method == 'getChatMember' and payload['user_id'] in {43, 44}:
                return True, {'result': {'status': 'member', 'user': {'id': payload['user_id'], 'is_bot': False}}}
            return original(method, payload, **kwargs)
        with patch('app.bst_service._telegram_api_post', side_effect=telegram):
            moderation.report(seller, '43', 'Private concern.', category='transaction', evidence='Private reference.')
            row = BSTSellerReport.query.one()
            bst.set_delegate(self.topic, '44', ['reports'], uid='7')
            moderation.request_information(seller, row.id, 'What occurred?', uid='44')
            with self.assertRaises(bst.BSTError):
                moderation.submit_information(row, '44', 'Another member’s response.')
            moderation.submit_information(row, '43', 'Private additional information.')
            moderation.close_report(seller, row.id, 'Reviewed.', uid='44', resolution='no_action')
            self.assertEqual((row.state, row.resolution), ('resolved', 'no_action'))
            self.assertFalse(any('Private additional information' in notice.body for notice in BSTNotice.query.all()))

    def test_private_strike_appeal_reverses_selected_record_and_audits_decision(self):
        from app import bst_seller_moderation as moderation
        from app.models import BSTSellerStrike

        seller = self.vendor(approved=True)
        moderation.discipline(seller, 'strike', 'Internal reason.', uid='7', category='listing',
                              severity='serious', public_summary='Approved summary.', expiry_days=2)
        strike = BSTSellerStrike.query.one()
        original = bst._telegram_api_post

        def telegram(method, payload, **kwargs):
            if method == 'getChatMember' and payload['user_id'] == 42:
                return True, {'result': {'status': 'member', 'user': {'id': 42, 'is_bot': False}}}
            return original(method, payload, **kwargs)

        with patch('app.bst_service._telegram_api_post', side_effect=telegram):
            moderation.appeal(seller, strike.id, '42', 'Private appeal.')
            with self.assertRaises(bst.BSTError):
                moderation.appeal(seller, strike.id, '42', 'Duplicate appeal.')
            item = BSTEvent.query.filter_by(action='strike_appeal').one()
            moderation.resolve_appeal(seller, item.id, True, 'Revised finding.', uid='7')
        self.assertIsNotNone(strike.removed_at)
        self.assertEqual(moderation.active_strikes(seller).count(), 0)
        self.assertEqual(BSTEvent.query.filter_by(action='strike_appeal_resolved').one().details['accepted'], True)

    def test_failed_deletion_retries_without_falsely_sending_removal_notice(self):
        with patch('app.bst_moderation.delete_telegram_message_outcome',
                   return_value=DeliveryOutcome(False, 'provider_rejected')):
            moderate(self.listing())
        self.assertEqual(BSTMessage.query.filter_by(action='delete').count(), 1)
        self.assertEqual(BSTEvent.query.filter_by(action='reminder').count(), 0)
        BSTMessage.query.update({'due_at': datetime.utcnow() - timedelta(seconds=1)})
        db.session.commit()
        maintain_messages()
        self.assertEqual(BSTMessage.query.filter_by(action='delete').count(), 0)
        self.assertEqual(BSTEvent.query.filter_by(action='reminder').count(), 1)

    def test_bot_permissions_and_dependent_options_checked_before_enabling(self):
        with patch('app.bst_service._telegram_api_post', return_value=(False, {})):
            with self.assertRaises(bst.BSTError):
                bst.save_topic('-1001', 7, 'Vendors', self.topic.options, True, self.topic, self.topic.version, uid='99')
        with self.assertRaises(bst.BSTError):
            bst.validate_options({'allow_photos': False, 'allow_albums': True})

    def test_web_management_and_one_mixed_queue_keep_bst_out_of_join_bulk_actions(self):
        vendor = self.vendor()
        test = GroupTest(title='Shared Queue Test', status='recruiting', created_by=self.admin.id)
        db.session.add(test)
        db.session.flush()
        part = Participation(user_id=self.admin.id, group_test_id=test.id, name='A participant', approved=False, denied=False)
        run = ResultAnalysisRun(group_test_id=test.id, source_kind='link', source_reference='https://example.com',
                                provider='openai', provider_model='model', status='failed', error_message='Failure')
        db.session.add_all([part, run])
        db.session.commit()
        self.login()
        response = self.client.get('/admin/action-queue')
        self.assertEqual(response.status_code, 200)
        body = response.get_data(as_text=True)
        self.assertIn('BST Application', body)
        self.assertIn('Join Request', body)
        self.assertIn('Inspect Failure', body)
        self.assertEqual(body.count('<table'), 1)
        self.assertEqual(body.count('class="part-checkbox"'), 1)
        for path in ['/admin/bst', f'/admin/bst/vendors/{vendor.id}', f'/admin/bst/topics/{self.topic.id}', '/admin/bst/vendors/new']:
            self.assertEqual(self.client.get(path).status_code, 200, path)
        self.client.post('/admin/action-queue/approve-selected', data={'part_ids': [str(part.id)]})
        db.session.refresh(vendor)
        self.assertEqual(vendor.status, 'pending')

    def test_web_decision_shared_with_bot_and_preserves_queue_destination(self):
        vendor = self.vendor()
        self.login()
        response = self.client.post(f'/admin/bst/vendors/{vendor.id}/decision',
                                    data={'action': 'approve', 'version': vendor.version, 'return_to': 'queue', 'type': 'bst', 'page': 2})
        self.assertEqual(response.status_code, 302)
        self.assertIn('/admin/action-queue', response.location)
        self.assertIn('type=bst', response.location)
        self.assertTrue(vendor.is_approved)
        self.callback(f'view:{vendor.id}', uid=7)
        self.assertTrue(any('Application: Approved' in payload.get('text', '') for _, payload in self.calls))

    def test_duplicate_updates_do_not_resubmit_or_duplicate_notifications(self):
        self.dm('/start bst_code')
        vendor = BSTVendor.query.one()
        vendor.draft = DATA
        db.session.commit()
        callback = {'id': 'one', 'from': {'id': 42}, 'data': f'bs:submit:{vendor.id}:{vendor.version}',
                    'message': {'message_id': 1, 'chat': {'id': 42, 'type': 'private'}}}
        self.post(callback=callback, update_id=88)
        self.post(callback=callback, update_id=88)
        self.assertEqual(BSTNotice.query.count(), 1)

    def test_topic_setup_and_admin_creation_work_entirely_through_bot(self):
        self.dm('/bstadmin -1001 9', uid=7)
        topic = BSTTopic.query.filter_by(thread_id=9).one()
        self.assertFalse(topic.enabled)
        self.callback(f'toggle:{topic.id}:enabled:{topic.version}', uid=7)
        self.assertTrue(topic.enabled)
        self.callback(f'create:{topic.id}', uid=7)
        for value in ['12345', *DATA.values()]:
            self.dm(value, uid=7)
        self.callback(f'preapprove:{topic.id}', uid=7)
        vendor = BSTVendor.query.filter_by(topic_id=topic.id, telegram_user_id='12345').one()
        self.assertTrue(bst.eligible(vendor))

    def test_web_config_and_preapproval_validate_and_persist(self):
        self.login()
        values = {'chat_id': '-1001', 'thread_id': 9, 'name': 'Second listings', 'enabled': 'y',
                  'allow_text': 'y', 'allow_photos': 'y', 'allow_albums': 'y', 'allow_captions': 'y', 'verify_email': 'y'}
        response = self.client.post('/admin/bst/topics/new', data=values)
        self.assertEqual(response.status_code, 302)
        topic = BSTTopic.query.filter_by(thread_id=9).one()
        self.assertTrue(bst.options(topic)['verify_email'])
        self.assertFalse(topic.enabled)
        activation = f'/admin/bst/topics/{topic.id}/activate'
        self.client.post(activation, data={'version': topic.version - 1})
        self.assertFalse(topic.enabled)
        self.client.post(activation, data={'version': topic.version})
        self.assertTrue(topic.enabled)
        response = self.client.post('/admin/bst/vendors/new', data=dict(DATA, topic_id=topic.id, telegram_user_id='45678'))
        self.assertEqual(response.status_code, 302)
        vendor = BSTVendor.query.filter_by(topic_id=topic.id).one()
        self.assertTrue(vendor.is_approved)
        self.assertFalse(bst.eligible(vendor))

    def test_queue_filters_and_pagination_apply_across_workload_types(self):
        from app.admin_queue import build_queue
        for number in range(27):
            vendor = bst.get_vendor(self.topic, str(10000 + number))
            vendor.draft = dict(DATA, vendor_name=f'Vendor {number}')
            vendor.status = 'pending'
            vendor.submitted_at = datetime.utcnow() + timedelta(seconds=number)
        db.session.commit()
        page, items = build_queue('closed', '', 1, 'all')
        self.assertEqual(page.total, 27)
        self.assertEqual(len(items), 25)
        self.assertTrue(all(item.kind == 'bst' for item in items))
        page, items = build_queue('all', '', 2, 'bst')
        self.assertEqual(len(items), 2)
        page, items = build_queue('all', 'Vendor 26', 1, 'all')
        self.assertEqual(len(items), 1)
        page, items = build_queue('all', '', 1, 'join')
        self.assertEqual(len(items), 0)

    def test_admin_notifications_escape_email_body_including_transport_fallback(self):
        from app.notifications import send_notification_message
        vendor = bst.get_vendor(self.topic, '42')
        vendor.draft = dict(DATA, vendor_name='<img src=x onerror=alert(1)>')
        db.session.commit()
        bst.submit(vendor, vendor.version)
        with patch('app.bst_service.send_notification_message', return_value='accepted') as deliver:
            bst.deliver_notices()
        email_body = deliver.call_args.kwargs['email_body']
        self.assertNotIn('<img', email_body)
        self.assertNotIn('&lt;img', email_body)
        self.assertIn('application is ready for review', email_body)
        with patch.dict('app.notifications._CHANNEL_SENDERS', {'discord': lambda *args: False}), \
                patch('app.notifications.send_mailjet_message', return_value=True) as email:
            send_notification_message(self.admin, 'discord', 'Subject', '<img src=x>', email_body=email_body)
        self.assertEqual(email.call_args.args[2], email_body)

    def test_group_approval_applies_to_another_topic_but_not_another_group(self):
        same = bst.save_topic('-1001', 8, 'Second topic', {}, True, uid='7')
        other = bst.save_topic('-1002', 8, 'Other group', {}, True, uid='99')
        approved = bst.preapprove(self.topic, '42', DATA, uid='7')
        self.assertEqual(bst.get_vendor(same, '42').id, approved.id)
        self.assertFalse(bst.get_vendor(other, '42').is_approved)
        self.assertTrue(bst.eligible(approved, same))
        self.assertFalse(bst.eligible(approved, other))
        same.options = {'verify_email': True}
        self.assertFalse(bst.eligible(approved, same))
        self.assertTrue(bst.eligible(approved, self.topic))

    def test_simple_approval_reuses_the_group_draft_and_can_be_revoked(self):
        vendor = bst.get_vendor(self.topic, '42')
        bst.set_approval_mode(self.topic, 'simple', uid='7')
        with self.assertRaises(bst.BSTError):
            bst.submit(vendor, vendor.version)
        approved = bst.preapprove(self.topic, '42', {}, uid='7')
        self.assertEqual(vendor.id, approved.id)
        self.assertTrue(bst.eligible(approved))
        bst.decide(approved, 'revoke', approved.version, 'Terms violated.', uid='7')
        self.assertFalse(bst.eligible(approved))

    def test_chat_migration_keeps_the_seller_group_identity(self):
        from app.telegram_migration import migrate_configured_chat

        vendor = bst.preapprove(self.topic, '42', DATA, uid='7')
        vendor_id, group_id = vendor.id, vendor.group_id
        migrate_configured_chat('-1001', '-1001001')
        self.assertEqual(self.topic.chat_id, '-1001001')
        self.assertEqual(self.topic.group.chat_id, '-1001001')
        self.assertEqual(self.topic.group_id, group_id)
        self.assertEqual(bst.get_vendor(self.topic, '42').id, vendor_id)

    def test_shared_cooldown_counts_each_listing_once_across_topics(self):
        from app import bst_cooldowns as cooldowns

        second = bst.save_topic('-1001', 8, 'Shared topic', {}, True, uid='7')
        independent = bst.save_topic('-1001', 9, 'Independent topic', {}, True, uid='7')
        vendor = bst.preapprove(self.topic, '42', DATA, uid='7')
        cooldowns.configure(self.topic, None, 'Shared', 60, 1, uid='7')
        cooldowns.configure(second, self.topic.cooldown_pool_id, '', None, None, uid='7')
        cooldowns.configure(independent, None, 'Independent', 60, 1, uid='7')
        self.assertIsNone(cooldowns.reserve(self.topic, vendor, 'album:1'))
        db.session.commit()
        self.assertIsNone(cooldowns.reserve(self.topic, vendor, 'album:1'))
        self.assertIn(cooldowns.COOLDOWN_REASON, cooldowns.reserve(second, vendor, 'message:2'))
        self.assertIsNone(cooldowns.reserve(independent, vendor, 'message:3'))
        db.session.commit()
        self.assertEqual(cooldowns.reserve(second, vendor, 'message:2'), cooldowns.REJECTED_LISTING)
        db.session.commit()
        cooldowns.configure_rank_benefits(self.topic, '0 | 2 | 60', uid='7')
        self.assertIsNone(cooldowns.reserve(second, vendor, 'message:4'))
        db.session.commit()
        self.assertIn(cooldowns.COOLDOWN_REASON, cooldowns.reserve(self.topic, vendor, 'message:5'))
        db.session.commit()
        cooldowns.change_seller_allowance(vendor, self.topic.cooldown_pool_id, 'override', 'Approved exception.',
                                          3, 60, 2, uid='7')
        self.assertIsNone(cooldowns.reserve(second, vendor, 'message:6'))
        db.session.commit()
        cooldowns.change_seller_allowance(vendor, self.topic.cooldown_pool_id, 'clear', 'Exception ended.',
                                          None, None, None, uid='7')
        self.assertIn(cooldowns.COOLDOWN_REASON, cooldowns.reserve(second, vendor, 'message:7'))
        db.session.commit()
        cooldowns.change_seller_allowance(vendor, self.topic.cooldown_pool_id, 'reset', 'Operator reset.',
                                          None, None, None, uid='7')
        self.assertIsNone(cooldowns.reserve(second, vendor, 'message:8'))

    def test_moving_a_topic_preserves_usage_in_both_pools_without_counting_future_posts_in_the_old_pool(self):
        from app import bst_cooldowns as cooldowns

        staying = bst.save_topic('-1001', 8, 'Staying in shared pool', {}, True, uid='7')
        destination = bst.save_topic('-1001', 9, 'Destination', {}, True, uid='7')
        vendor = bst.preapprove(self.topic, '42', DATA, uid='7')
        cooldowns.configure(self.topic, None, 'Shared', 60, 2, uid='7')
        cooldowns.configure(staying, self.topic.cooldown_pool_id, '', None, None, uid='7')
        cooldowns.configure(destination, None, 'Destination', 60, 1, uid='7')
        self.assertIsNone(cooldowns.reserve(self.topic, vendor, 'message:21'))
        db.session.commit()

        cooldowns.configure(self.topic, destination.cooldown_pool_id, '', None, None, uid='7')
        self.assertEqual(cooldowns.posting_eligibility(staying, vendor).remaining, 1)
        self.assertIn(cooldowns.COOLDOWN_REASON, cooldowns.reserve(destination, vendor, 'message:22'))
        db.session.commit()

        cooldowns.configure(self.topic, destination.cooldown_pool_id, 'Destination', 60, 2, uid='7')
        self.assertIsNone(cooldowns.reserve(self.topic, vendor, 'message:23'))
        db.session.commit()
        self.assertEqual(cooldowns.posting_eligibility(staying, vendor).remaining, 1)

        cooldowns.configure(self.topic, staying.cooldown_pool_id, '', None, None, uid='7')
        cooldowns.configure(staying, self.topic.cooldown_pool_id, 'Shared', 60, 3, uid='7')
        self.assertEqual(cooldowns.posting_eligibility(staying, vendor).remaining, 1)

    def test_cooldown_preview_names_affected_topics_and_rejects_stale_confirmation(self):
        from app import bst_cooldowns as cooldowns

        staying = bst.save_topic('-1001', 8, 'Staying in shared pool', {}, True, uid='7')
        destination = bst.save_topic('-1001', 9, 'Destination', {}, True, uid='7')
        cooldowns.configure(self.topic, None, 'Shared', 60, 2, uid='7')
        old_pool = self.topic.cooldown_pool_id
        cooldowns.configure(staying, old_pool, '', None, None, uid='7')
        cooldowns.configure(destination, None, 'Destination', 60, 1, uid='7')
        new_pool = destination.cooldown_pool_id
        with self.assertRaisesRegex(bst.BSTError, 'unique in this group'):
            cooldowns.preview(self.topic, new_pool, 'Shared', 120, 2, uid='7')
        preview = cooldowns.preview(self.topic, new_pool, 'Renamed', 120, 2, uid='7')

        for expected in [self.topic.name, staying.name, destination.name, 'Renamed', '120 minutes']:
            self.assertIn(expected, preview.summary)
        self.assertEqual(self.topic.cooldown_pool_id, old_pool)

        cooldowns.configure(destination, new_pool, 'Destination', 240, 1, uid='7')
        with self.assertRaisesRegex(bst.BSTError, 'changed since'):
            cooldowns.configure(self.topic, new_pool, 'Renamed', 120, 2, uid='7', expected=preview.token)
        db.session.rollback()
        self.assertEqual(self.topic.cooldown_pool_id, old_pool)
        preview = cooldowns.preview(self.topic, new_pool, 'Renamed', 120, 2, uid='7')
        cooldowns.configure(self.topic, new_pool, 'Renamed', 120, 2, uid='7', expected=preview.token)
        self.assertEqual(self.topic.cooldown_pool_id, new_pool)

    def test_telegram_cooldown_confirmation_cannot_apply_a_different_preview_or_survive_revocation(self):
        prefix = f'savesetting:{self.topic.id}:pool:'

        def telegram_preview(value):
            self.callback(f'manage:{self.topic.id}:pool', uid=7)
            self.dm(value, uid=7)
            return prefix + bst.conversation('7')['preview_token'][:16]

        old_button = telegram_preview('Old | 60 | 1')
        new_button = telegram_preview('New | 30 | 2')
        self.callback(old_button, uid=7)
        self.assertIsNone(self.topic.cooldown_pool_id)
        self.callback(new_button, uid=7)
        self.assertIsNotNone(self.topic.cooldown_pool_id)
        original_pool = self.topic.cooldown_pool_id

        disable_button = telegram_preview('0')
        self.group_admins.clear()
        self.callback(disable_button, uid=7)
        self.assertEqual(self.topic.cooldown_pool_id, original_pool)

    def test_delegation_is_scoped_and_rechecked_after_revocation(self):
        other = bst.save_topic('-1002', 8, 'Other group', {}, True, uid='99')
        seller = bst.preapprove(self.topic, '42', DATA, uid='7')
        bst.set_delegate(self.topic, '43', ['topics'], uid='7')
        bst.set_approval_mode(self.topic, 'simple', uid='43')
        with self.assertRaises(bst.BSTError):
            bst.decide(seller, 'revoke', seller.version, 'Rule violation.', uid='43')
        with self.assertRaises(bst.BSTError):
            bst.set_delegate(self.topic, '44', ['topics'], uid='43')
        with self.assertRaises(bst.BSTError):
            bst.set_approval_mode(other, 'simple', uid='43')
        bst.set_delegate(self.topic, '43', [], uid='7')
        with self.assertRaises(bst.BSTError):
            bst.set_approval_mode(self.topic, 'formal', uid='43')

    def test_suspension_blocks_approved_seller_across_topics_until_expiry(self):
        second = bst.save_topic('-1001', 8, 'Second topic', {}, True, uid='7')
        seller = bst.preapprove(self.topic, '42', DATA, uid='7')
        bst.decide(seller, 'suspend', seller.version, 'Moderation review.', uid='7', suspension_hours=1)
        self.assertTrue(seller.is_approved)
        self.assertFalse(bst.eligible(seller, second))
        expiry = datetime.utcnow() - timedelta(seconds=1)
        bst.active_suspensions(seller).one().ends_at = expiry
        seller.suspended_until = expiry
        self.assertTrue(bst.eligible(seller, second))
        bst.decide(seller, 'suspend', seller.version, 'Second review.', uid='7')
        self.assertFalse(bst.eligible(seller, second))
        bst.decide(seller, 'reinstate', seller.version, 'Review closed.', uid='7')
        self.assertTrue(bst.eligible(seller, second))

    def test_worker_applies_suspension_tag_and_restores_the_rank(self):
        from app import bst_reputation as rep
        from app.bst_tags import maintain_tags

        seller = bst.preapprove(self.topic, '42', DATA, uid='7')
        rep.configure(self.topic, '0 | Starter | 🌱 | Starter', True, uid='7')
        remote_tag = None

        def telegram(method, payload):
            nonlocal remote_tag
            if method == 'getMe':
                return True, {'result': {'id': 900}}
            if method == 'getChatMember' and payload['user_id'] == 900:
                return True, {'result': {'status': 'administrator', 'can_manage_tags': True}}
            if method == 'getChatMember' and payload['user_id'] == 7:
                return True, {'result': {'status': 'administrator'}}
            if method == 'getChatMember':
                return True, {'result': {'status': 'member', 'tag': remote_tag}}
            if method == 'setChatMemberTag':
                remote_tag = payload['tag']
                return True, {'result': True}
            return True, {'result': True}

        with patch('app.bst_service._telegram_api_post', side_effect=telegram):
            maintain_tags()
            self.assertEqual(remote_tag, 'Starter')
            bst.decide(seller, 'suspend', seller.version, 'Review.', uid='7')
            maintain_tags()
            self.assertEqual(remote_tag, 'Suspended')
            bst.decide(seller, 'reinstate', seller.version, 'Review complete.', uid='7')
            maintain_tags()
            self.assertEqual(remote_tag, 'Starter')
            remote_tag = 'Manual'
            bst.decide(seller, 'suspend', seller.version, 'Second review.', uid='7')
            maintain_tags()
            self.assertEqual(remote_tag, 'Manual')

    def test_tag_sync_retries_a_rate_limited_permission_check_without_applying_a_tag_early(self):
        from app import bst_reputation as rep
        from app.bst_tags import maintain_tags

        seller = bst.preapprove(self.topic, '42', DATA, uid='7')
        rep.configure(self.topic, '0 | Starter | 🌱 | Starter', True, uid='7')
        member = {'status': 'administrator', 'can_manage_tags': True}
        with patch('app.bst_service._telegram_api_post') as api:
            for successes_before_limit in ([], [(True, {'result': {'id': 900}})]):
                with self.subTest(successes_before_limit=successes_before_limit):
                    seller.tag_due_at = datetime.utcnow()
                    db.session.commit()
                    api.reset_mock()
                    api.side_effect = [*successes_before_limit, (False, {'error': 'flood_control', 'retry_after': 120})]
                    checked_at = datetime.utcnow()
                    maintain_tags()
                    self.assertEqual(seller.tag_sync_status, 'flood_control')
                    self.assertIsNone(seller.tag_synced_at)
                    self.assertGreaterEqual(seller.tag_due_at, checked_at + timedelta(seconds=120))
                    self.assertEqual(api.call_count, len(successes_before_limit) + 1)

            seller.tag_due_at = datetime.utcnow()
            db.session.commit()
            api.side_effect = [(True, {'result': {'id': 900}}), (True, {'result': member}),
                               (True, {'result': {'status': 'member'}}), (True, {'result': True})]
            maintain_tags()
            self.assertEqual(seller.tag_applied, 'Starter')
            self.assertIsNotNone(seller.tag_synced_at)

    def test_inflight_tag_result_preserves_the_newer_desired_state(self):
        from app import bst_reputation as rep
        from app.bst_tags import maintain_tags

        seller = bst.preapprove(self.topic, '42', DATA, uid='7')
        rep.configure(self.topic, '0 | Starter | | Starter', True, uid='7')
        remote = []
        original = bst._telegram_api_post

        def telegram(method, payload, **kwargs):
            if method == 'getChatMember' and payload['user_id'] == 900:
                return True, {'result': {'status': 'administrator', 'can_manage_tags': True}}
            if method == 'getChatMember' and payload['user_id'] == 42:
                return True, {'result': {'status': 'member', 'tag': remote[-1] if remote else None}}
            if method == 'setChatMemberTag':
                remote.append(payload['tag'])
                if len(remote) == 1:
                    bst.decide(seller, 'suspend', seller.version, 'Temporary review.', uid='7')
                return True, {'result': True}
            return original(method, payload, **kwargs)

        with patch('app.bst_service._telegram_api_post', side_effect=telegram):
            maintain_tags()
            self.assertEqual(seller.tag_desired, 'Suspended')
            self.assertEqual(seller.tag_sync_status, 'pending')
            maintain_tags()
            self.assertEqual(remote, ['Starter', 'Suspended'])
            self.assertEqual(seller.tag_confirmed, 'Suspended')
            self.assertEqual(seller.tag_sync_status, 'synced')

    def test_directory_and_leaderboard_are_independent_and_group_scoped(self):
        from app import bst_reputation as rep

        other = bst.save_topic('-1002', 8, 'Other group', {}, True, uid='99')
        seller = bst.preapprove(self.topic, '42', DATA, uid='7')
        bst.preapprove(other, '44', DATA, uid='99')
        bst.get_vendor(self.topic, '45')
        rep.configure_marketplace(self.topic, show_directory=True, show_leaderboard=False, uid='7')
        member = {'status': 'member', 'user': {'id': 43, 'is_bot': False}}
        with patch('app.bst_service._telegram_api_post', return_value=(True, {'result': member})):
            matches = rep.marketplace_sellers(self.topic, '43', 'directory', 0, 'vendor')
            self.assertEqual(matches, [(seller, 0)])
            with self.assertRaises(bst.BSTError):
                rep.marketplace_sellers(self.topic, '43', 'leaderboard', 0)
            with self.assertRaises(bst.BSTError):
                rep.marketplace_sellers(other, '43', 'directory', 0)

    def test_member_web_marketplace_hides_private_fields_and_rechecks_group_membership(self):
        from app import bst_reputation as rep
        from app import bst_seller_moderation as moderation

        member = User(username='market-member', email='market@example.com', telegram_user_id='43')
        member.set_password('secret')
        db.session.add(member)
        db.session.commit()
        seller = bst.preapprove(self.topic, '42', DATA, uid='7')
        restricted = bst.save_topic('-1001', 9, 'Needs verified email', {'verify_email': True}, True, uid='7')
        other = bst.save_topic('-1002', 8, 'Other group', {}, True, uid='99')
        other_seller = bst.preapprove(other, '44', dict(DATA, vendor_name='Other seller'), uid='99')
        rep.configure_marketplace(other, True, False, uid='99')
        rep.configure_marketplace(self.topic, True, False, show_strike_count=True, uid='7')
        rep.set_public_description(seller, '42', '<b>Public seller bio</b>')
        moderation.report(seller, '43', 'Never publish this report')
        moderation.discipline(seller, 'strike', 'Never publish this reason', public_summary='Approved summary', uid='7')

        listing = f'/bst/market/{self.topic.code}'
        profile = f'{listing}/sellers/{seller.id}'
        self.assertEqual(self.client.get(profile).status_code, 302)
        self.client.post('/login', data={'username': 'market-member', 'password': 'secret'})
        self.assertIn(DATA['vendor_name'], self.client.get(listing + '?q=vendor').get_data(as_text=True))
        self.assertEqual(self.client.get(listing + '?view=leaderboard').status_code, 404)
        self.assertEqual(self.client.get(f'{listing}/sellers/{other_seller.id}').status_code, 404)
        response = self.client.get(profile)
        self.assertEqual(response.status_code, 200)
        body = response.get_data(as_text=True)
        for expected in ('&lt;b&gt;Public seller bio&lt;/b&gt;', '1 active strikes', 'Report privately in Telegram'):
            self.assertIn(expected, body)
        for private in (DATA['email'], DATA['dispute_process'], restricted.name, 'Never publish', 'Approved summary'):
            self.assertNotIn(private, body)
        rep.configure_marketplace(self.topic, True, False, show_strike_count=True, show_strike_summaries=True, uid='7')
        self.assertIn('Approved summary', self.client.get(profile).get_data(as_text=True))
        former = {'status': 'left', 'user': {'id': 43, 'is_bot': False}}
        with patch('app.bst_service._telegram_api_post', return_value=(True, {'result': former})):
            self.assertEqual(self.client.get(profile).status_code, 404)
            self.assertEqual(self.client.get(listing).status_code, 404)
        rep.configure_marketplace(self.topic, False, False, uid='7')
        self.assertEqual(self.client.get(profile).status_code, 404)

    def test_private_reports_and_strike_actions_respect_group_authority(self):
        from app import bst_seller_moderation as moderation
        from app.models import BSTSellerReport, BSTSellerStrike

        seller = bst.preapprove(self.topic, '42', DATA, uid='7')
        original_api = bst._telegram_api_post

        def telegram(method, payload, **kwargs):
            if method == 'getChatMember' and payload['user_id'] == 43:
                return True, {'result': {'status': 'member', 'user': {'id': 43, 'is_bot': False}}}
            return original_api(method, payload, **kwargs)

        with patch('app.bst_service._telegram_api_post', side_effect=telegram):
            moderation.report(seller, '43', 'Private transaction concern.')
            with self.assertRaises(bst.BSTError):
                moderation.report(seller, '43', 'Duplicate.')
            report = BSTSellerReport.query.one()
            self.assertFalse(any('Private transaction concern' in row.body for row in BSTNotice.query.all()))
            with self.assertRaises(bst.BSTError):
                moderation.close_report(seller, report.id, 'Close.', uid='43')
            moderation.close_report(seller, report.id, 'Reviewed.', uid='7')
            self.assertIsNotNone(report.closed_at)
            moderation.discipline(seller, 'strike', 'Selling rules violated.', uid='7')
            strike = BSTSellerStrike.query.one()
            moderation.discipline(seller, 'remove', 'Appeal accepted.', uid='7', strike_id=strike.id)
            self.assertIsNotNone(strike.removed_at)

    def test_first_time_reporter_can_recover_in_private_and_must_confirm_before_submission(self):
        from app.models import BSTSellerReport

        seller = bst.preapprove(self.topic, '42', DATA, uid='7')
        original_api = bst._telegram_api_post

        def telegram(method, payload, **kwargs):
            if method == 'sendMessage' and kwargs.get('require_private_interaction'):
                return False, {'error': 'destination_not_started'}
            return original_api(method, payload, **kwargs)

        with patch('app.bst_bot._telegram_api_post', side_effect=telegram):
            self.post(self.listing(uid=43, text='/report', reply_to_message={'message_id': 10, 'from': {'id': 42}}))
        token = bst.conversation('43')['token']
        self.dm(f'/start bsr_{token}', uid=44)
        self.assertFalse(bst.conversation('44'))
        self.dm(f'/start bsr_{token}', uid=43)
        self.callback(f'reportcat:{seller.id}:listing', uid=43)
        self.dm('Private test concern', uid=43)
        self.dm('skip', uid=43)
        pending = bst.conversation('43')
        self.assertEqual(pending['mode'], 'confirm_report')
        self.assertEqual(BSTSellerReport.query.count(), 0)
        self.callback(f'reportconfirm:{pending["token"]}', uid=44)
        self.assertEqual(BSTSellerReport.query.count(), 0)
        self.callback(f'reportconfirm:{pending["token"]}', uid=43)
        self.callback(f'reportconfirm:{pending["token"]}', uid=43)
        row = BSTSellerReport.query.one()
        self.assertEqual((row.reporter_id, row.vendor_id, row.description), ('43', seller.id, 'Private test concern'))
        self.assertFalse(any('Private test concern' in payload.get('text', '') for method, payload in self.calls
                             if method == 'sendMessage' and str(payload.get('chat_id')) == self.topic.chat_id))

    def test_vouches_require_membership_and_can_be_withdrawn(self):
        from app import bst_reputation as rep

        seller = bst.preapprove(self.topic, '42', DATA, uid='7')
        with self.assertRaises(bst.BSTError):
            rep.record_vouch(seller, '42', 'add', uid='42', expected_version=0)
        with patch('app.bst_service._telegram_api_post', return_value=(True, {'result': {
                'status': 'left', 'user': {'id': 43, 'is_bot': False}}})):
            with self.assertRaises(bst.BSTError):
                rep.record_vouch(seller, '43', 'add', uid='43', expected_version=0)
        with patch('app.bst_service._telegram_api_post', return_value=(True, {'result': {
                'status': 'member', 'user': {'id': 43, 'is_bot': False}}})):
            rep.record_vouch(seller, '43', 'add', uid='43', expected_version=0)
            with self.assertRaises(bst.BSTError):
                rep.record_vouch(seller, '43', 'add', uid='43', expected_version=0)
        self.assertEqual(rep.reputation(seller), (1, 'New Seller'))
        rep.record_vouch(seller, '43', 'withdraw', uid='43', expected_version=1)
        self.assertEqual(rep.reputation(seller), (0, 'New Seller'))
        self.assertEqual(BSTEvent.query.filter(BSTEvent.action.like('vouch_%')).count(), 2)

    def test_vouch_rate_limit_covers_multiple_sellers_in_the_group(self):
        from app import bst_reputation as rep

        first = bst.preapprove(self.topic, '42', DATA, uid='7')
        second = bst.preapprove(self.topic, '44', DATA, uid='7')
        rep.configure(self.topic, '0 | Starter | |', False, daily_limit=1, uid='7')
        with patch('app.bst_service._telegram_api_post', return_value=(True, {'result': {
                'status': 'member', 'user': {'id': 43, 'is_bot': False}}})):
            rep.record_vouch(first, '43', 'add', uid='43', expected_version=0)
            with self.assertRaisesRegex(bst.BSTError, 'limit'):
                rep.record_vouch(second, '43', 'add', uid='43', expected_version=0)

    def test_bst_draft_does_not_capture_reply_to_unrelated_bot_workflow(self):
        self.dm('/start bst_code')
        vendor = BSTVendor.query.one()
        from app.bst_bot import handle_message
        handled = handle_message({'chat': {'id': 42, 'type': 'private'}, 'from': {'id': 42},
                                  'text': 'Some other correction', 'reply_to_message': {'message_id': 99999}}, '', '')
        self.assertFalse(handled)
        self.assertEqual(vendor.draft, {})

    def test_full_application_is_paginated_and_uses_the_submitted_snapshot(self):
        vendor = bst.get_vendor(self.topic, '42')
        guarantee = 'Guarantees. ' * 200
        vendor.draft = dict(DATA, guarantees=guarantee, dispute_process='Specific dispute process.')
        db.session.commit()
        bst.submit(vendor, vendor.version)
        vendor.draft = dict(vendor.draft, dispute_process='New draft must stay out of this review.')
        db.session.commit()

        pages = []
        for page in range(8):
            start = len(self.calls)
            self.callback(f'details:{vendor.id}:{page}:-1:new', uid=7)
            sent = [payload for method, payload in self.calls[start:] if method == 'sendMessage']
            self.assertEqual(len(sent), 1)
            pages.append(sent[0]['text'])
            buttons = [button for row in sent[0]['reply_markup']['inline_keyboard'] for button in row]
            if not any(button['text'] == 'Next' for button in buttons):
                break
        self.assertGreater(len(pages), 1)
        self.assertIn('Specific dispute process.', '\n'.join(pages))
        self.assertNotIn('New draft must stay out', '\n'.join(pages))
        self.assertEqual(sum(page.count('Guarantees.') for page in pages), 200)

    def test_application_reuses_card_and_explicit_withdrawal_preserves_approval(self):
        db.session.add(NotificationConfig(key='telegram_bot_token', value='900:fixture'))
        db.session.commit()
        self.dm('/start bst_code')
        for value in DATA.values():
            self.dm(value)
        vendor = BSTVendor.query.one()
        self.assertEqual(sum(method == 'sendMessage' for method, _ in self.calls), 1)
        self.assertEqual(sum(method == 'editMessageText' for method, _ in self.calls), 5)
        self.callback(f'submit:{vendor.id}:{vendor.version}')
        self.assertEqual(sum(method == 'sendMessage' for method, _ in self.calls), 1)
        self.assertEqual(sum(method == 'editMessageText' for method, _ in self.calls), 6)
        bst.decide(vendor, 'approve', vendor.version, uid='7')
        bst.save_answer(vendor, 'guarantees', 'New guarantee', vendor.version)
        bst.submit(vendor, vendor.version)
        version = vendor.version
        self.callback(f'edit:{vendor.id}:guarantees')
        self.assertEqual(vendor.status, 'pending')
        self.callback(f'withdraw:{vendor.id}:{version}')
        self.assertEqual(vendor.status, 'pending')
        self.callback(f'withdrawconfirm:{vendor.id}:{version}')
        self.assertEqual(vendor.status, 'draft')
        self.assertEqual(vendor.approved['guarantees'], DATA['guarantees'])
        self.assertTrue(bst.eligible(vendor))
        self.assertEqual(BSTEvent.query.filter_by(vendor_id=vendor.id, action='withdraw_application').count(), 1)
        with self.assertRaises(bst.BSTError):
            bst.decide(vendor, 'approve', version, uid='7')

    def test_application_resumes_in_another_topic_and_lists_only_group_posting_eligibility(self):
        from app.models import BSTPosting

        sibling = BSTTopic(group=self.topic.group, chat_id=self.topic.chat_id, thread_id=8, name='Gear BST',
                           code='gear-code', enabled=True, options={'verify_email': True})
        other = BSTTopic(group=BSTGroup(chat_id='-1002'), chat_id='-1002', thread_id=7,
                         name='Separate marketplace', code='separate-code', enabled=True, options={})
        db.session.add_all([sibling, other])
        db.session.commit()
        self.dm('/start bst_code')
        self.dm('Shared seller')
        self.dm('/start bst_gear-code')
        vendor = BSTVendor.query.one()
        self.assertEqual(vendor.topic_id, self.topic.id)
        self.assertEqual(vendor.draft['vendor_name'], 'Shared seller')
        self.assertIn('email', self.calls[-1][1]['text'].lower())

        vendor.draft = dict(DATA, vendor_name='Shared seller')
        db.session.commit()
        bst.submit(vendor, vendor.version)
        bst.decide(vendor, 'approve', vendor.version, uid='7')
        self.callback(f'posting:{vendor.id}:0')
        sent = [payload['text'] for method, payload in self.calls if method in {'sendMessage', 'editMessageText'}]
        self.assertIn('Vendor listings — Can post now', sent[-1])
        self.assertIn('Gear BST — Verify your approved email', sent[-1])
        self.assertNotIn('Separate marketplace', sent[-1])
        self.assertEqual(BSTPosting.query.count(), 0)

    def test_reviewer_previews_requested_fields_and_stale_confirmation_is_rejected(self):
        vendor = self.vendor()
        self.callback(f'decide:{vendor.id}:changes:{vendor.version}:0', uid=7)
        self.dm('Explain the warranty.', uid=7)
        token = bst.conversation('7')['token']
        self.callback(f'reviewfield:{vendor.id}:{token}:guarantees', uid=7)
        self.assertEqual(vendor.status, 'pending')
        shown = [payload['text'] for method, payload in self.calls if method in {'sendMessage', 'editMessageText'}]
        self.assertIn('Fields to revise: Vendor guarantees', shown[-1])
        self.callback(f'reviewconfirm:{vendor.id}:{token}', uid=7)
        self.callback(f'reviewconfirm:{vendor.id}:{token}', uid=7)
        self.assertEqual(vendor.status, 'changes')
        decision = BSTEvent.query.filter_by(vendor_id=vendor.id, action='changes').one()
        self.assertEqual(decision.details['requested_fields'], ['guarantees'])
        self.assertIn('Fields to revise: Vendor guarantees', BSTNotice.query.filter_by(event_id=decision.id).one().body)

    def test_pending_queue_uses_submission_order_and_deep_link_requires_group_role(self):
        first = self.vendor()
        second = bst.get_vendor(self.topic, '43')
        second.draft = dict(DATA, vendor_name='Earlier submission')
        db.session.commit()
        bst.submit(second, second.version)
        second.submitted_at = first.submitted_at - timedelta(hours=1)
        other = BSTTopic(group=BSTGroup(chat_id='-1002'), chat_id='-1002', thread_id=7,
                         name='Other group', code='elsewhere', options={}, enabled=True)
        db.session.add(other)
        db.session.commit()
        private = bst.get_vendor(other, '42')
        private.draft = dict(DATA, vendor_name='Private other seller')
        db.session.commit()
        bst.submit(private, private.version)

        self.dm(f'/start bsrqueue_{self.topic.id}', uid=7)
        menu = [payload for method, payload in self.calls if method == 'sendMessage'][-1]
        self.assertIn(f'bs:view:{second.id}:0', str(menu['reply_markup']))
        self.assertIn('Earlier submission', menu['reply_markup']['inline_keyboard'][0][0]['text'])
        self.assertNotIn('Private other seller', str(menu))
        self.dm(f'/start bsrview_{private.id}', uid=7)
        self.assertIn('do not have permission', self.calls[-1][1]['text'])

        self.callback(f'decide:{first.id}:approve:{first.version}:0', uid=7)
        token = bst.conversation('7')['token']
        self.group_admins.clear()
        self.callback(f'reviewconfirm:{first.id}:{token}', uid=7)
        self.assertEqual(first.status, 'pending')
        self.assertFalse(first.is_approved)

    def test_native_reviewer_digest_and_reminder_deduplicate_and_require_bot_interaction(self):
        from app import bst_review_alerts as alerts
        from app.models import BSTReviewPreference

        alerts.preference(self.topic, '7', mode='digest', reminder_hours=24)
        first = self.vendor()
        second = bst.get_vendor(self.topic, '43')
        second.draft = DATA
        db.session.commit()
        bst.submit(second, second.version)
        preference = db.session.get(BSTReviewPreference, (self.topic.group_id, '7'))
        preference.digest_due_at = datetime.utcnow() - timedelta(seconds=1)
        db.session.commit()
        original_api = bst._telegram_api_post
        with patch('app.bst_service._telegram_api_post', wraps=original_api) as api:
            bst.deliver_notices()
            bst.deliver_notices()
        sends = [call for call in api.call_args_list if call.args[0] == 'sendMessage']
        self.assertEqual(len(sends), 1)
        self.assertEqual(sends[0].args[1]['chat_id'], '7')
        self.assertIn('2 B/S/T applications', sends[0].args[1]['text'])
        self.assertIn(f'bsrqueue_{self.topic.id}', sends[0].args[1]['text'])
        self.assertTrue(sends[0].kwargs['require_private_interaction'])
        self.assertEqual(BSTNotice.query.filter_by(recipient='reminder:tga:7').count(), 2)
        bst.withdraw(first, first.version, first.telegram_user_id)
        reminder = BSTNotice.query.join(BSTEvent).filter(BSTEvent.vendor_id == first.id).filter(
            BSTNotice.recipient == 'reminder:tga:7').one()
        reminder.next_attempt_at = datetime.utcnow() - timedelta(seconds=1)
        db.session.commit()
        bst.deliver_notices()
        self.assertEqual(reminder.delivery_error, 'review_alert_superseded')

    def test_web_review_renders_custom_snapshot_and_requires_confirm_action(self):
        self.topic.group.application_definition = {'questions': [['vendor_name', 'Shop name', True],
            ['returns', 'Returns policy', True]], 'rules': '', 'verify_email': False}
        vendor = bst.get_vendor(self.topic, '42')
        vendor.draft = {'vendor_name': 'Example shop', 'returns': 'Accept returns within 30 days.'}
        db.session.commit()
        bst.submit(vendor, vendor.version)
        self.topic.group.application_definition = {'questions': [['vendor_name', 'Seller name', True]],
                                                   'rules': '', 'verify_email': False}
        db.session.commit()
        self.login()
        page = self.client.get(f'/admin/bst/vendors/{vendor.id}').get_data(as_text=True)
        self.assertIn('Returns policy', page)
        self.assertIn('Accept returns within 30 days.', page)
        self.assertIn('No email provided', page)
        response = self.client.post(f'/admin/bst/vendors/{vendor.id}/decision', data={
            'preview': 'changes', 'version': vendor.version, 'requested_fields': 'returns', 'reason': 'Add exceptions',
        })
        self.assertEqual(response.status_code, 200)
        self.assertIn('Fields to revise: Returns policy', response.get_data(as_text=True))
        self.assertEqual(vendor.status, 'pending')

    def test_reminders_are_rate_limited_and_failed_dms_use_temporary_topic_notice(self):
        from app.bst_moderation import reminder
        with patch('app.bst_moderation.send_telegram_interactive_message', side_effect=[None, '10001']) as send:
            reminder(self.topic, '42', 'Approval required.')
            reminder(self.topic, '42', 'Approval required.')
        self.assertEqual(send.call_count, 2)
        self.assertEqual(send.call_args.args[0], '-1001')
        row = BSTMessage.query.filter_by(action='reminder').one()
        self.assertAlmostEqual((row.due_at - datetime.utcnow()).total_seconds(), 60, delta=3)

    def test_anonymous_posts_are_not_attributed_to_an_approved_admin(self):
        self.vendor(uid='7', approved=True)
        with patch('app.bst_moderation.delete_telegram_message_outcome', return_value=DELETED) as delete:
            moderate(self.listing(uid=7, sender_chat={'id': -1001}))
        delete.assert_called_once()

    def test_same_update_cannot_run_bst_form_commands_from_edits(self):
        self.post({'message_id': 1, 'chat': {'id': 42, 'type': 'private'}, 'from': {'id': 42},
                   'text': '/start bst_code'}, edited=True)
        self.assertEqual(BSTVendor.query.count(), 0)

    def test_unlinked_start_and_help_offer_bst_without_requiring_gtm_registration(self):
        db.session.add(NotificationConfig(key='service_base_url', value='https://gtm.example'))
        db.session.commit()
        self.dm('/start')
        self.assertIn('BST applicants do not need a GTM account', self.calls[-1][1]['text'])
        self.assertEqual(self.calls[-1][1]['reply_markup']['inline_keyboard'][-1][0]['url'],
                         'https://gtm.example/profile#telegram-link')
        self.dm('/help')
        self.assertIn('/bstadmin', self.calls[-1][1]['text'])
        self.assertEqual(User.query.filter_by(telegram_user_id='42').count(), 0)

    def test_cancelling_bot_decision_clears_old_reason_prompt(self):
        vendor = self.vendor()
        self.callback(f'decide:{vendor.id}:deny:{vendor.version}', uid=7)
        self.assertEqual(bst.conversation('7')['mode'], 'review_reason')
        self.callback(f'view:{vendor.id}', uid=7)
        self.assertEqual(bst.conversation('7'), {})
        self.dm('This is not a denial reason.', uid=7)
        self.assertEqual(vendor.status, 'pending')

    def test_notice_is_not_replayed_after_an_exception_during_send(self):
        self.vendor()
        row = BSTNotice.query.one()
        with patch('app.bst_service.send_notification_message', side_effect=RuntimeError('receipt lost')) as send:
            bst.deliver_notices()
            row.next_attempt_at = datetime.utcnow() - timedelta(seconds=1)
            db.session.commit()
            bst.deliver_notices()
        send.assert_called_once()
        self.assertTrue(row.complete)
        self.assertEqual(row.attempts, 1)
        self.assertEqual(row.delivery_error, 'uncertain')

    def test_vendor_notice_respects_flood_pause_and_stops_on_permanent_failure(self):
        notice_event = bst.event(self.topic, 'decision')
        row = BSTNotice(event_id=notice_event.id, recipient='tg:42', subject='Decision', body='Approved')
        db.session.add(row)
        db.session.commit()
        with patch('app.bst_service._telegram_api_post', side_effect=[
            (False, {'error': 'flood_control', 'retry_after': 600}),
            (False, {'error': 'destination_blocked'}),
        ]) as api:
            bst.deliver_notices()
            self.assertFalse(row.complete)
            self.assertEqual(row.attempts, 0)
            self.assertGreater(row.next_attempt_at, datetime.utcnow() + timedelta(seconds=590))
            self.assertEqual(row.delivery_error, 'flood_control')
            bst.deliver_notices()
            api.assert_called_once()
            row.next_attempt_at = datetime.utcnow()
            db.session.commit()
            bst.deliver_notices()
            self.assertTrue(row.complete)
            self.assertEqual(row.attempts, 1)
            self.assertEqual(row.delivery_error, 'destination_blocked')
            self.assertTrue(api.call_args.kwargs['personal'])
            self.assertTrue(api.call_args.kwargs['require_private_interaction'])

    def test_interrupted_vendor_notice_is_not_replayed(self):
        row = BSTNotice(event_id=bst.event(self.topic, 'decision').id, recipient='tg:42',
                        subject='Decision', body='Approved', started_at=datetime.utcnow() - timedelta(minutes=11))
        db.session.add(row)
        db.session.commit()
        with patch('app.bst_service._telegram_api_post') as api:
            bst.deliver_notices()
        api.assert_not_called()
        self.assertTrue(row.complete)
        self.assertEqual(row.delivery_error, 'worker_interrupted')

    def test_linked_group_admin_receives_configured_channel_without_gtm_admin_promotion(self):
        group_admin = User(username='group-admin', email='group-admin@example.com', password_hash='unused',
                           telegram_user_id='7', notification_channel='email', is_admin=False)
        db.session.add(group_admin)
        db.session.commit()
        self.vendor()
        self.assertEqual(BSTNotice.query.filter_by(recipient=f'gtm:{group_admin.id}').count(), 0)
        with patch('app.bst_service.send_notification_message', return_value='accepted') as send:
            bst.deliver_notices()
        self.assertEqual(BSTNotice.query.filter_by(recipient=f'gtm:{group_admin.id}').count(), 1)
        channels = [call.args[1] for call in send.call_args_list]
        self.assertIn('email', channels)
        self.assertIn('discord', channels)
        self.assertFalse(group_admin.is_admin)

    def test_group_admin_authority_is_scoped_to_the_actual_group(self):
        other = BSTTopic(group=BSTGroup(chat_id='-1002'), chat_id='-1002', thread_id=7, name='Other group', code='other', options={})
        db.session.add(other)
        db.session.commit()
        self.assertFalse(bst.can_manage('7', other.chat_id))
        self.assertTrue(bst.can_manage('7', self.topic.chat_id))


if __name__ == '__main__':
    unittest.main()
