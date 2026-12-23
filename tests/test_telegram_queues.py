import os
import re
from concurrent.futures import ThreadPoolExecutor
from datetime import datetime, timedelta
from pathlib import Path
from tempfile import TemporaryDirectory
from threading import Barrier, Event
from unittest.mock import patch

import pytest
from sqlalchemy.exc import OperationalError

from app import create_app, db
from app.discord_delivery import complete_delivery, next_delivery
from app.models import GroupTest, NotificationConfig, Participation, RootOutbox, TelegramDelivery, TelegramInbox, TelegramInteraction, TelegramStatusDigestEvent, User
from app.routes import _queue_status_update
from app.telegram_batching import batch_announcement, plain_html
from app.telegram_delivery import add_broadcast, plan_next_digest, process_next_delivery, reconcile_digests, status_targets
from app.telegram_queue import process_next_update, reap
from tests.telegram_fixtures import api_message, telegram_update


CONFIG = {
    'telegram_webhook_secret': 'test-webhook',
    'telegram_bot_token': '42:test-token',
    'telegram_status_chat_id': '-100123_7',
    'telegram_digest_enabled': 'true',
    'discord_bot_token': 'discord-test-token',
    'discord_status_channel_id': '123',
    'root_status_channel_id': 'root-test',
}
HEADERS = {'X-Telegram-Bot-Api-Secret-Token': CONFIG['telegram_webhook_secret']}


@pytest.fixture(scope='module')
def app():
    with TemporaryDirectory() as directory:
        yield from _queue_app(Path(directory))


def _queue_app(directory):
    url = os.getenv('GTT_QUEUE_TEST_DATABASE_URL')
    instance = create_app({
        'TESTING': True,
        'SQLALCHEMY_DATABASE_URI': url or f'sqlite:///{directory / "queue.db"}',
        'NOTIFICATION_LOG_PATH': str(directory / 'notifications.log'),
        'SECRET_KEY': 'queue-test-only',
    })
    with instance.app_context():
        if not url:
            db.create_all()
        elif NotificationConfig.query.first() is not None:
            pytest.fail('GTT_QUEUE_TEST_DATABASE_URL must point to an empty, disposable migrated database')
        db.session.add_all(NotificationConfig(key=key, value=value) for key, value in CONFIG.items())
        db.session.commit()
    yield instance
    with instance.app_context():
        db.engine.dispose()


def _update(update_id, chat):
    return telegram_update({'update_id': update_id, 'message': {
        'chat': {'id': chat, 'type': 'private'}, 'text': '/testing hidden fixture',
    }})


def test_concurrent_ingress_and_consumer_claims(app):
    barrier = Barrier(2)
    update = _update(1234, 51)

    def post():
        barrier.wait()
        return app.test_client().post('/telegram/webhook', json=update, headers=HEADERS).status_code

    def consume():
        with app.app_context():
            barrier.wait()
            return process_next_update()

    with ThreadPoolExecutor(2) as pool, patch('app.routes._handle_telegram_update') as handler:
        assert list(pool.map(lambda _: post(), range(2))) == [200, 200]
        handler.assert_not_called()
        with app.app_context():
            row = TelegramInbox.query.filter_by(update_id=1234).one()
            assert row.state == 'pending'
            assert b'hidden fixture' not in row.payload
        assert sorted(pool.map(lambda _: consume(), range(2))) == [False, True]
        handler.assert_called_once()
    with app.app_context():
        row = TelegramInbox.query.filter_by(update_id=1234).one()
        assert (row.state, row.payload) == ('delivered', None)


def test_ingress_retries_when_write_fails_or_queue_is_full(app):
    client = app.test_client()
    update = _update(1233, 51)
    with patch('app.routes.enqueue_update', side_effect=OperationalError('INSERT', {}, RuntimeError())), \
            patch('app.routes._handle_telegram_update') as handler:
        response = client.post('/telegram/webhook', json=update, headers=HEADERS)
        handler.assert_not_called()
        assert (response.status_code, response.headers['Retry-After']) == (503, '5')
    with patch('app.telegram_queue._INBOX_BYTES', 1):
        response = client.post('/telegram/webhook', json=update, headers=HEADERS)
        assert (response.status_code, response.headers['Retry-After']) == (503, '5')
    with app.app_context():
        assert TelegramInbox.query.filter_by(update_id=1233).count() == 0


def test_link_preview_update_survives_ingress_and_worker_dispatch(app):
    preview = {'url': 'https://example.test', 'is_disabled': False}
    update = telegram_update({'update_id': 1232, 'edited_message': {
        'chat': {'id': -10052, 'type': 'supergroup'},
        'from': {'id': 52},
        'text': 'Updated post',
        'reply_to_message': {'text': preview['url'], 'link_preview_options': preview},
    }})
    with patch('app.bst_moderation.moderate') as moderate:
        response = app.test_client().post('/telegram/webhook', json=update, headers=HEADERS)
        assert (response.status_code, response.json) == (200, {'ok': True})
        moderate.assert_not_called()
        with app.app_context():
            row = TelegramInbox.query.filter_by(update_id=1232).one()
            assert (row.state, row.lane) == ('pending', 'chat:-10052')
            assert process_next_update()
            assert (row.state, row.payload) == ('delivered', None)
        moderate.assert_called_once_with(update['edited_message'], edited=True)


def test_stale_preparation_recovers_and_processing_is_not_replayed(app):
    client = app.test_client()
    for update_id in (1235, 1236, 1237):
        assert client.post('/telegram/webhook', json=_update(update_id, 52), headers=HEADERS).status_code == 200
    with app.app_context():
        first, second, _ = TelegramInbox.query.filter(TelegramInbox.update_id >= 1235).order_by(TelegramInbox.id).all()
        now = datetime.utcnow()
        first.state = 'processing'
        first.available_at = now - timedelta(seconds=1)
        second.state = 'preparing'
        second.attempts = 1
        second.available_at = now - timedelta(seconds=1)
        db.session.commit()
        with patch('app.routes._handle_telegram_update') as handler:
            assert not process_next_update()
            reap(TelegramInbox, now)
            assert process_next_update()
            assert process_next_update()
            assert [call.args[0].event.text for call in handler.call_args_list] == ['/testing hidden fixture'] * 2
        assert (first.state, first.payload, second.state, second.attempts) == ('uncertain', None, 'delivered', 2)


def test_solitary_digest_and_provider_retry_do_not_resend_success(app):
    with app.app_context():
        user = User(username='queue-author', email='queue@example.test', password_hash='test')
        db.session.add(user)
        db.session.flush()
        test = GroupTest(title='Solitary status', status='testing', created_by=user.id)
        db.session.add(test)
        _queue_status_update(test, 'recruiting')
        db.session.commit()
        event = TelegramStatusDigestEvent.query.filter_by(test_id=test.id).one()
        assert event.due_at > event.created_at
        assert not plan_next_digest()
        event.due_at = datetime.utcnow() - timedelta(seconds=1)
        db.session.commit()
        assert plan_next_digest()
        with patch('app.telegram_delivery._telegram_api_post', side_effect=[
            (False, {'error': 'flood_control', 'retry_after': 600}),
            (True, {'result': {'message_id': 123}}),
        ]) as telegram:
            assert process_next_delivery()
            assert process_next_delivery()
            row_id, attempt, destination, private, _ = next_delivery(CONFIG['discord_bot_token'])
            assert (destination, private) == ('123', False)
            complete_delivery(row_id, attempt, ('delivered', None, '5'))
            assert not process_next_delivery()
            reconcile_digests(datetime.utcnow())
            assert event.sent_at is None
            row = TelegramDelivery.query.filter_by(event_key=event.delivery_key, provider='telegram').one()
            assert (row.state, row.error) == ('pending', 'flood_control')
            assert row.available_at > datetime.utcnow() + timedelta(seconds=590)
            row.available_at = datetime.utcnow()
            db.session.commit()
            assert process_next_delivery()
            assert not process_next_delivery()
            assert telegram.call_count == 2
            assert telegram.call_args.args[1]['message_thread_id'] == 7
            assert next_delivery(CONFIG['discord_bot_token']) is None
        assert RootOutbox.query.filter_by(event_key=f'announcement:{event.delivery_key}:0').count() == 1
        reconcile_digests(datetime.utcnow())
        assert event.sent_at is not None


def test_slow_chat_preserves_order_but_does_not_block_another_chats_callback(app):
    from app.notifications import answer_telegram_callback_query, download_telegram_photo

    entered, release = Event(), Event()
    client = app.test_client()
    for update in (*(telegram_update({'update_id': update_id, 'message': {
        'chat': {'id': -10081, 'type': 'supergroup'}, 'message_thread_id': thread,
        'document': {'file_id': 'test-file'}, 'from': {'id': 81},
    }}) for update_id, thread in ((9001, 7), (9002, 8))), telegram_update({
        'update_id': 9003, 'callback_query': {
            'id': 'callback-9003', 'from': {'id': 82}, 'data': 'fixture',
            'message': {'chat': {'id': -10082, 'type': 'supergroup'}, 'message_thread_id': 7},
        },
    })):
        assert client.post('/telegram/webhook', json=update, headers=HEADERS).status_code == 200

    def handle(dispatched, config):
        if dispatched.kind == 'message' and not entered.is_set():
            download_telegram_photo(dispatched.event.document.file_id)
        elif dispatched.kind == 'callback':
            assert answer_telegram_callback_query(dispatched.event.id)

    def download(token, file_id, max_bytes):
        entered.set()
        assert release.wait(5)

    def run():
        with app.app_context():
            return process_next_update()

    with patch('app.routes._handle_telegram_update', side_effect=handle), \
            patch('app.notifications.download_telegram_file', side_effect=download), \
            patch('app.notifications.call_telegram', return_value=True) as api, ThreadPoolExecutor(1) as pool:
        # Claim the first chat's message before queueing work in the other lane.
        with app.app_context():
            callback = TelegramInbox.query.filter_by(update_id=9003).one()
            callback.available_at = datetime.utcnow() + timedelta(minutes=1)
            db.session.commit()
        busy_chat = pool.submit(run)
        try:
            assert entered.wait(5)
            with app.app_context():
                callback = TelegramInbox.query.filter_by(update_id=9003).one()
                callback.available_at = datetime.utcnow()
                db.session.commit()
                assert process_next_update(callbacks_only=True)
                api.assert_called_once()
                assert api.call_args.args[1:] == ('answerCallbackQuery', {'callback_query_id': 'callback-9003'})
                assert callback.state == 'delivered'
                assert TelegramInbox.query.filter_by(update_id=9002).one().state == 'pending'
                assert not process_next_update()
        finally:
            release.set()
        assert busy_chat.result(timeout=5)
        assert run()


def test_deferred_ephemeral_menu_tracks_confirmed_id_without_replaying_update(app):
    from app.notifications import send_telegram_interactive_message
    from app.telegram_client import TelegramFailure
    from app.telegram_responses import process_next_response

    update = _update(9004, 83)
    assert app.test_client().post('/telegram/webhook', json=update, headers=HEADERS).status_code == 200
    workflow = {'kind': 'publicresults', 'user': '83', 'command': '91', 'thread': None,
                'ephemeral': True, 'timeout': 300}

    def handle(*args):
        with pytest.raises(TelegramFailure, match='queued'):
            send_telegram_interactive_message('-100123', 'private fixture content', receiver_user_id=83,
                                             continuation=workflow)

    with app.app_context(), patch('app.routes._handle_telegram_update', side_effect=handle) as handler:
        with patch('app.notifications.call_telegram', side_effect=TelegramFailure('busy', 'At capacity')):
            assert process_next_update()
        assert TelegramInbox.query.filter_by(update_id=9004).one().state == 'delivered'
        row = TelegramDelivery.query.filter_by(provider='response', state='pending').one()
        assert 'private fixture content' not in str(row.payload)
        assert not TelegramInteraction.query.filter_by(telegram_user_id='83').first()
        row.available_at = datetime.utcnow()
        db.session.commit()
        message = api_message(-100123, 0).model_copy(update={'ephemeral_message_id': 701})
        with patch('app.notifications.call_telegram', return_value=message.model_dump(mode='json', exclude_none=True)) as send:
            assert process_next_response()
            assert not process_next_response()
            send.assert_called_once()
        handler.assert_called_once()
        assert row.state == 'delivered' and row.payload is None
        interaction = TelegramInteraction.query.filter_by(telegram_user_id='83').one()
        assert (interaction.bot_message_id, interaction.is_ephemeral) == ('701', True)


def test_ambiguous_interactive_send_is_not_replayed(app):
    from app.notifications import send_telegram_interactive_message
    from app.telegram_client import TelegramFailure

    with app.app_context(), patch('app.notifications.call_telegram', side_effect=TelegramFailure('uncertain', 'timeout')) as api:
        count = TelegramDelivery.query.filter_by(provider='response').count()
        assert send_telegram_interactive_message('84', 'test', continuation={'kind': 'plain'}) is None
        api.assert_called_once()
        assert TelegramDelivery.query.filter_by(provider='response').count() == count


def test_missing_bst_card_is_replaced_once_with_the_latest_queued_content(app):
    from app.telegram_client import TelegramFailure
    from app.telegram_limits import observe_chat
    from app.telegram_responses import enqueue_response, process_next_response

    with app.app_context():
        token = CONFIG['telegram_bot_token']
        observe_chat(token, '988', 'private', private_interaction=True)
        for text in ('Old card', 'Latest card'):
            assert enqueue_response('editMessageText', {'chat_id': '988', 'message_id': 17, 'text': text},
                                    continuation={'kind': 'plain', 'bst_card_edit': True})
        db.session.commit()
        unavailable = TelegramFailure('message_edit_unavailable', 'Original message missing')
        with patch('app.notifications.call_telegram', side_effect=[unavailable, unavailable, {'message_id': 18}]) as api:
            assert process_next_response()
            assert process_next_response()
            assert process_next_response()
        assert [call.args[1] for call in api.call_args_list] == ['editMessageText', 'editMessageText', 'sendMessage']
        assert api.call_args.args[2] == {'chat_id': '988', 'text': 'Latest card'}


def test_deferred_group_notification_rechecks_opt_out_without_email_fallback(app):
    from app.notifications import send_notification_message
    from app.telegram_responses import process_next_response

    with app.app_context():
        user = User(username='opt-out', email='opt-out@example.test', password_hash='fixture',
                    telegram_chat_id='985', telegram_user_id='985', notification_channel='telegram')
        db.session.add(user)
        db.session.flush()
        test = GroupTest(title='Deferred notification', status='testing', created_by=user.id)
        db.session.add(test)
        db.session.flush()
        db.session.add(Participation(group_test_id=test.id, user_id=user.id, approved=True))
        db.session.commit()
        with patch('app.notifications._telegram_api_post', return_value=(False, {'error': 'flood_control'})) as api, \
                patch('app.notifications.send_mailjet_message') as email:
            assert send_notification_message(user, 'telegram', 'Notice', 'Body', report_outcome=True,
                                             group_test_id=test.id) == 'queued'
            row = TelegramDelivery.query.filter_by(provider='response', state='pending').one()
            row.available_at = datetime.utcnow() - timedelta(seconds=1)
            user.receive_group_test_notifications = False
            db.session.commit()
            assert process_next_response()
            assert row.state == 'suppressed'
            api.assert_called_once()
            email.assert_not_called()


def test_linked_telegram_notification_uses_email_until_current_bot_is_started(app):
    from app.notifications import send_notification_message
    from app.telegram_limits import observe_chat

    chat_id = '986'
    start = telegram_update({'update_id': 9010, 'message': {
        'chat': {'id': int(chat_id), 'type': 'private'}, 'from': {'id': int(chat_id)}, 'text': '/start',
    }})
    with app.app_context():
        user = User(username='existing-link', email='existing-link@example.test', password_hash='fixture',
                    telegram_chat_id=chat_id, telegram_user_id=chat_id, notification_channel='telegram')
        db.session.add(user)
        db.session.commit()
        observe_chat('41:old-bot', chat_id, 'private', private_interaction=True)

        with patch('app.notifications.call_telegram', return_value={'message_id': 78}) as api, \
                patch('app.notifications.send_mailjet_message', return_value='accepted') as email:
            assert send_notification_message(user, 'telegram', 'Notice', 'Telegram body', email_body='Email body',
                                             report_outcome=True) == 'accepted'
            api.assert_not_called()
            email.assert_called_once_with(user, 'Notice', 'Email body', report_outcome=True)

            assert app.test_client().post('/telegram/webhook', json=start, headers=HEADERS).status_code == 200
            assert process_next_update()
            assert 'fully linked' in api.call_args.args[2]['text']
            assert 'notifications are restored' in api.call_args.args[2]['text']
            api.reset_mock()
            email.reset_mock()

            assert send_notification_message(user, 'telegram', 'Notice', 'Telegram body',
                                             report_outcome=True) == 'delivered'
            api.assert_called_once_with(CONFIG['telegram_bot_token'], 'sendMessage',
                                        {'chat_id': chat_id, 'text': 'Telegram body'})
            email.assert_not_called()
            assert user.telegram_user_id == user.telegram_chat_id == chat_id


def test_queued_account_notification_without_interaction_flag_still_requires_start(app):
    from app.telegram_responses import enqueue_response, process_next_response

    with app.app_context():
        user = User(username='queued-link', email='queued-link@example.test', password_hash='fixture',
                    telegram_chat_id='987', telegram_user_id='987', notification_channel='telegram')
        db.session.add(user)
        db.session.flush()
        assert enqueue_response('sendMessage', {'chat_id': '987', 'text': 'Notice'}, personal=True,
                                continuation={'kind': 'personal', 'user': user.id, 'chat': '987'})
        db.session.commit()
        row = TelegramDelivery.query.filter_by(provider='response', state='pending').one()

        with patch('app.notifications.call_telegram') as api:
            assert process_next_response()
            api.assert_not_called()
        assert (row.state, row.error) == ('failed', 'destination_not_started')


def test_health_snapshot_rejects_old_worker_after_replacement(app, monkeypatch):
    from app import worker_health

    stamp = 1000
    monkeypatch.setattr(worker_health, 'time', lambda: stamp)
    with app.app_context():
        old = worker_health.WorkerHealth()
        old.publish()
        stamp += 1
        new = worker_health.WorkerHealth()
        for state in ('retrying', 'working', 'idle'):
            new.observe('analysis', state)
        new.publish()
        stamp += 1
        old.publish(stopping=True)
        snapshot = worker_health.worker_dashboard()
        assert snapshot['state'] == 'Running'
        assert snapshot['age'] == 1
        assert snapshot['services']['analysis']['failures'] == snapshot['services']['analysis']['recoveries'] == 1
        stamp += 121
        assert worker_health.worker_dashboard()['state'] == 'Stale'
        old.publish()
        assert worker_health.worker_dashboard()['age'] == 0


def test_membership_webhook_requires_secret_and_reauthorizes_only_after_private_message(app):
    from app.notifications import _telegram_api_post

    token = CONFIG['telegram_bot_token']
    client = app.test_client()

    def membership(update_id, status, previous):
        bot = {'id': 42, 'is_bot': True, 'first_name': 'Bot'}
        return {'update_id': update_id, 'my_chat_member': {
            'date': 1767225600, 'chat': {'id': 91, 'type': 'private'},
            'from': {'id': 91, 'is_bot': False, 'first_name': 'Fixture'},
            'new_chat_member': {'status': status, 'user': bot, **({'until_date': 0} if status == 'kicked' else {})},
            'old_chat_member': {'status': previous, 'user': bot, **({'until_date': 0} if previous == 'kicked' else {})},
        }}

    def post(update):
        assert client.post('/telegram/webhook', json=update, headers=HEADERS).status_code == 200
        assert process_next_update()

    def private_delivery():
        return _telegram_api_post('sendMessage', {'chat_id': '91', 'text': 'notice'},
                                  personal=True, require_private_interaction=True)

    with app.app_context(), patch('app.notifications.call_telegram', return_value={'message_id': 71}) as api:
        assert client.post('/telegram/webhook', json=membership(9005, 'kicked', 'member')).status_code == 403
        post(membership(9005, 'kicked', 'member'))
        assert private_delivery()[1]['error'] == 'destination_suppressed'
        post(membership(9006, 'member', 'kicked'))
        assert private_delivery()[1]['error'] == 'destination_suppressed'
        api.assert_not_called()
        post(telegram_update({'update_id': 9007, 'message': {
            'chat': {'id': 91, 'type': 'private'}, 'from': {'id': 91}, 'text': '/start',
        }}))
        from app.telegram_limits import reserve_telegram_call
        reserve_telegram_call(token, 'getChat', {'chat_id': '91'}, personal=True, require_private_interaction=True)
        assert private_delivery()[0]


def test_migration_response_reconciles_settings_without_redirecting_old_message(app):
    from app.notifications import _telegram_api_post
    from app.telegram_client import TelegramFailure
    from app.telegram_migration import reconcile_configured_chats

    with app.app_context():
        row = NotificationConfig(key='builtin_submitcoa_allowed_chat_ids', value='-923, -924')
        db.session.add(row)
        db.session.commit()
        with patch('app.notifications.call_telegram', side_effect=TelegramFailure(
                'chat_migrated', 'moved', migrate_to_chat_id=-1000923)) as api:
            assert _telegram_api_post('deleteMessage', {'chat_id': '-923', 'message_id': 10})[1]['error'] == 'chat_migrated'
            api.assert_called_once()
        reconcile_configured_chats(CONFIG['telegram_bot_token'])
        assert row.value == '-1000923, -924'
        with patch('app.notifications.call_telegram', return_value={'message_id': 11}) as api:
            assert _telegram_api_post('sendMessage', {'chat_id': '-923', 'text': 'fixture'})[0]
            assert api.call_args.args[2]['chat_id'] == '-1000923'


def test_retryable_coa_download_does_not_consume_prompt_or_create_duplicate(app):
    from io import BytesIO
    from types import SimpleNamespace
    from app.models import PublicResult
    from app.telegram_client import TelegramFailure

    client = app.test_client()
    with app.app_context():
        db.session.add_all([
            NotificationConfig(key='builtin_submitcoa_enabled', value='true'),
            User(username='retry-coa', email='coa-retry@example.test', password_hash='unused',
                 telegram_user_id='94', telegram_chat_id='94'),
            TelegramInteraction(kind='coa_prompt', chat_id='94', telegram_user_id='94', bot_message_id='11',
                                expires_at=datetime.utcnow() + timedelta(hours=1)),
        ])
        db.session.commit()
        update = telegram_update({'update_id': 9008, 'message': {
            'chat': {'id': 94, 'type': 'private'}, 'from': {'id': 94},
            'document': {'file_id': 'fixture', 'file_name': 'coa.pdf', 'mime_type': 'application/pdf'},
            'reply_to_message': {'message_id': 11},
        }})
        assert client.post('/telegram/webhook', json=update, headers=HEADERS).status_code == 200
        upload = BytesIO(b'fixture')
        upload.filename = 'coa.pdf'
        with patch('app.notifications.download_telegram_file', side_effect=[
                TelegramFailure('busy', 'at capacity', retry_after=60), upload]), \
                patch('app.routes.upload_result_image', return_value='public-results/retry.pdf'), \
                patch('app.routes.enqueue_analysis', return_value=SimpleNamespace(id=12)), \
                patch('app.notifications.call_telegram', return_value={'message_id': 12}):
            assert process_next_update()
            row = TelegramInbox.query.filter_by(update_id=9008).one()
            prompt = TelegramInteraction.query.filter_by(kind='coa_prompt', chat_id='94').one()
            assert row.state == 'pending' and row.error == 'busy'
            assert row.available_at >= datetime.utcnow() + timedelta(seconds=55)
            assert prompt.closed_at is None and prompt.next_attempt_at is None
            assert PublicResult.query.filter_by(submission_chat_id='94').count() == 0
            row.available_at = datetime.utcnow()
            db.session.commit()
            assert process_next_update()
            assert not process_next_update()
            assert PublicResult.query.filter_by(submission_chat_id='94').count() == 1
            assert prompt.closed_at is not None


def test_oversized_mention_payloads_keep_tokens_and_legal_keyboards(app):
    users = [f'@member_{i:03d}' for i in range(125)]
    ids = list(range(201, 321))
    escaped = '\U0001f600 &amp; &lt;name&gt;'
    tokens = users + [f'<a href="tg://user?id={i}">{escaped}</a>' for i in ids]
    buttons = [{'label': 'Open', 'url': f'https://example.test/{i}'} for i in range(105)]
    head = '<b>Announcement ' + '\U0001f600&amp;' * 1300 + '</b>'

    def mentions(value):
        return '<i>' + ('long ' * 850) + value + '</i>'

    chunks = batch_announcement([head], tokens, mentions, buttons)
    combined = '\n'.join(text for text, _ in chunks)
    assert re.findall(r'@member_[0-9]+', combined) == users
    assert re.findall(r'<a href="tg://user\?id=(\d+)">' + re.escape(escaped) + '</a>', combined) == list(map(str, ids))
    assert plain_html(combined).count('\U0001f600') == 1300 + len(ids)
    for text, _ in chunks:
        assert 0 < len(plain_html(text).encode('utf-16-le')) // 2 <= 4096
        assert text.count('<a ') + len(re.findall(r'@member_[0-9]+', text)) <= 80
    with app.app_context():
        targets = status_targets(CONFIG)
        add_broadcast('sized-mentions', {'telegram': targets['telegram']}, [head], tokens, mentions, buttons, datetime.utcnow())
        rows = TelegramDelivery.query.filter_by(event_key='sized-mentions').order_by(TelegramDelivery.part).all()
        keyboards = [row.payload['reply_markup']['inline_keyboard'] for row in rows if 'reply_markup' in row.payload]
        assert all(sum(map(len, keyboard)) <= 100 for keyboard in keyboards)
        assert all(1 <= len(row) <= 8 for keyboard in keyboards for row in keyboard)
        assert [button['url'] for keyboard in keyboards for row in keyboard for button in row] == [button['url'] for button in buttons]
        first_text, second_text = [row.payload['text'] for row in rows[:2]]
        db.session.commit()
        responses = iter([
            (True, {'result': {'message_id': 1}}),
            (False, {'error': 'flood_control', 'retry_after': 60}),
            (False, {'error': 'uncertain'}),
        ])
        with patch('app.telegram_delivery._telegram_api_post',
                   side_effect=lambda *a, **k: next(responses, (True, {}))) as telegram:
            assert process_next_delivery()
            assert process_next_delivery()
            assert not process_next_delivery()
            rows[1].available_at = datetime.utcnow()
            db.session.commit()
            while process_next_delivery():
                pass
        texts = [call.args[1]['text'] for call in telegram.call_args_list]
        assert texts[:3] == [first_text, second_text, second_text]
        assert texts.count(first_text) == 1
        assert [row.state for row in rows] == ['delivered', 'uncertain'] + ['delivered'] * (len(rows) - 2)
