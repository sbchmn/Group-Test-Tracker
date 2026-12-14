import asyncio
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path
from tempfile import TemporaryDirectory
from threading import Barrier
from unittest.mock import patch

from aiogram.exceptions import TelegramNetworkError, TelegramRetryAfter
from aiogram.methods import DeleteEphemeralMessage, EditEphemeralMessageText, SendMessage
from aiogram.types import File, Message
import pytest

from app import create_app, db
from app.models import NotificationConfig, TelegramInbox
from app.notifications import (
    _telegram_api_post, delete_telegram_ephemeral_message, download_telegram_photo,
    edit_telegram_ephemeral_message, send_telegram_interactive_message,
)
from app.telegram_client import TelegramFailure, _Runtime
from app.telegram_limits import observe_chat, record_telegram_failure, reserve_telegram_call
from tests.telegram_fixtures import api_message, telegram_update


TOKEN = '123456:test-credential'


@pytest.fixture
def apps():
    with TemporaryDirectory() as directory:
        yield from _create_apps(Path(directory))


def _create_apps(tmp_path):
    settings = {
        'TESTING': True,
        'SQLALCHEMY_DATABASE_URI': f'sqlite:///{tmp_path / "test.db"}',
        'NOTIFICATION_LOG_PATH': str(tmp_path / 'notifications.log'),
    }
    first, second = create_app(settings), create_app(settings)
    with first.app_context():
        db.create_all()
        db.session.add_all([
            NotificationConfig(key='telegram_bot_token', value=TOKEN),
            NotificationConfig(key='telegram_bot_username', value='TestBot'),
            NotificationConfig(key='telegram_webhook_secret', value='webhook-secret'),
        ])
        db.session.commit()
    yield first, second
    for app in (first, second):
        with app.app_context():
            rate_engine = app.extensions.get('telegram_rate_engine')
            if rate_engine:
                rate_engine.dispose()
            db.engine.dispose()


def test_native_ephemeral_methods_share_one_bot_and_session(apps):
    first, _ = apps
    reply = api_message(-10042, 0).model_copy(update={'ephemeral_message_id': 99})
    with first.app_context(), patch(
        'app.telegram_client.AiohttpSession.make_request', autospec=True, side_effect=[reply, True, True],
    ) as api:
        assert send_telegram_interactive_message('-10042', 'Menu', 7, receiver_user_id=42,
                                                reply_to_ephemeral_message_id=12) == '99'
        assert edit_telegram_ephemeral_message('-10042', 42, 99, 'Updated')
        assert delete_telegram_ephemeral_message('-10042', 42, 99)
    calls = [call.args for call in api.call_args_list]
    assert [type(args[2]) for args in calls] == [SendMessage, EditEphemeralMessageText, DeleteEphemeralMessage]
    assert all(args[0] is calls[0][0] and args[1] is calls[0][1] for args in calls)
    message = calls[0][2]
    assert message.ephemeral_message_parameters.receiver_user_id == 42
    assert message.reply_parameters.ephemeral_message_id == 12
    assert message.message_thread_id == 7


def test_send_message_result_preserves_link_preview_options(apps):
    first, _ = apps
    preview = {'url': 'https://example.test', 'is_disabled': False}
    message = telegram_update({'message': {
        'from': {'id': 123456, 'is_bot': True},
        'text': preview['url'],
        'link_preview_options': preview,
    }})['message']
    with first.app_context(), patch(
        'app.telegram_client.AiohttpSession.make_request', return_value=Message.model_validate(message),
    ):
        ok, response = _telegram_api_post('sendMessage', {'chat_id': '42', 'text': preview['url']})
    assert ok
    assert response['result'] == message


def test_bot_pause_is_shared_and_never_blindly_retries(apps):
    first, second = apps
    message = SendMessage(chat_id=42, text='test')
    with patch('app.telegram_limits.time', return_value=100), patch(
        'app.telegram_client.AiohttpSession.make_request',
        side_effect=[
            TelegramRetryAfter(method=message, message=f'redact {TOKEN}', retry_after=12),
            TelegramNetworkError(method=message, message=f'redact {TOKEN}'),
        ],
    ) as api:
        with first.app_context():
            ok, outcome = _telegram_api_post('sendMessage', {'chat_id': '42', 'text': 'test'})
            assert not ok and outcome['retry_after'] == 12
        with second.app_context():
            ok, outcome = _telegram_api_post('answerCallbackQuery', {'callback_query_id': 'next'})
            assert not ok and outcome['error'] == 'flood_control'
    assert api.call_count == 1


def test_independent_workers_reserve_group_capacity_atomically(apps):
    barrier = Barrier(2)

    def reserve(app, topic):
        with app.app_context():
            barrier.wait(timeout=3)
            try:
                reserve_telegram_call(TOKEN, 'sendMessage', {'chat_id': '-10042', 'message_thread_id': topic})
            except TelegramFailure as exc:
                return exc.code
            return 'admitted'

    # With a frozen monotonic clock that crosses the local deadline immediately
    # on contention, no real sleep is necessary.
    with patch('app.telegram_limits.time', return_value=100), patch(
        'app.telegram_limits.monotonic', side_effect=[0, 0, 10],
    ), ThreadPoolExecutor(max_workers=2) as workers:
        jobs = [workers.submit(reserve, app, topic) for topic, app in enumerate(apps, 1)]
        assert sorted(job.result() for job in jobs) == ['admitted', 'locally_rate_limited']


def test_size_limited_download_and_ambiguous_network_failure(apps):
    first, _ = apps

    async def stream(*args, **kwargs):
        yield b'123'
        yield b'456'

    with first.app_context(), patch('app.telegram_client.AiohttpSession.make_request', return_value=File(
        file_id='file', file_unique_id='unique', file_path='documents/file.pdf',
    )), patch('app.telegram_client.AiohttpSession.stream_content', stream):
        assert download_telegram_photo('file', max_bytes=5) is None
        upload = download_telegram_photo('file', max_bytes=6)
        assert upload.filename == 'file.pdf'
        assert upload.read() == b'123456'

    error = TelegramNetworkError(method=SendMessage(chat_id=42, text='test'), message=TOKEN)
    with first.app_context(), patch('app.telegram_client.AiohttpSession.make_request', side_effect=error) as api:
        ok, outcome = _telegram_api_post('sendMessage', {'chat_id': '42', 'text': 'test'})
        assert not ok
        assert outcome['error'] == 'uncertain'
        assert TOKEN not in str(outcome)
        api.assert_called_once()


def test_runtime_closes_its_session_and_rejects_late_work():
    runtime = _Runtime()
    assert runtime.run(asyncio.sleep(0, result='ready')) == 'ready'
    runtime.close()
    with pytest.raises(TelegramFailure, match='at capacity'):
        runtime.run(asyncio.sleep(0))


def test_webhook_rejects_invalid_and_oversized_updates_without_reserving(apps):
    first, _ = apps
    client = first.test_client()
    headers = {'X-Telegram-Bot-Api-Secret-Token': 'webhook-secret'}
    for malformed in ([], {'message': {}}, {'update_id': 8, 'message': None},
                      {'update_id': True, 'message': {}}, {'update_id': 8, 'message': {'chat': {}}}):
        assert client.post('/telegram/webhook', json=malformed, headers=headers).status_code == 400
    assert client.post('/telegram/webhook', json={'x': 'a' * (1024 * 1024)}, headers=headers).status_code == 413
    with first.app_context():
        assert TelegramInbox.query.count() == 0


def test_retired_bot_retorts_never_send_even_if_old_settings_remain(apps):
    first, _ = apps
    with first.app_context():
        db.session.add(NotificationConfig(key='telegram_bot_retorts_enabled', value='true'))
        db.session.commit()
    update = telegram_update({'message': {
        'chat': {'id': -10042, 'type': 'supergroup'},
        'from': {'id': 42, 'is_bot': True},
        'text': '/help@TestBot',
        'reply_to_message': {'text': '/help@TestBot', 'from': {'id': 24}},
    }})
    with patch('app.telegram_client.AiohttpSession.make_request') as api:
        response = first.test_client().post('/telegram/webhook', json=update,
                                           headers={'X-Telegram-Bot-Api-Secret-Token': 'webhook-secret'})
        assert response.status_code == 200
        from app.telegram_queue import process_next_update
        with first.app_context():
            assert process_next_update()
        api.assert_not_called()


def test_recent_credential_error_does_not_suspend_a_rotated_token(apps):
    first, second = apps
    with first.app_context():
        record_telegram_failure(TOKEN, {}, TelegramFailure('credentials_invalid', 'test'))
    with second.app_context():
        with pytest.raises(TelegramFailure, match='credentials are suspended'):
            reserve_telegram_call(TOKEN, 'sendMessage', {'chat_id': '42'})
        reserve_telegram_call(TOKEN, 'getMe', {})
        reserve_telegram_call('123456:rotated', 'sendMessage', {'chat_id': '42'})


def test_private_reminder_requires_interaction_and_block_does_not_expire(apps):
    first, second = apps
    with first.app_context(), patch('app.telegram_client.AiohttpSession.make_request',
                                   return_value=api_message(42, 17)) as api:
        assert send_telegram_interactive_message('42', 'notice', background=True) is None
        api.assert_not_called()
        observe_chat(TOKEN, 42, 'private', private_interaction=True)
        assert send_telegram_interactive_message('42', 'notice', background=True) == '17'
        record_telegram_failure(TOKEN, {'chat_id': 42}, TelegramFailure('destination_blocked', 'blocked'))
    with second.app_context(), patch('app.telegram_limits.time', return_value=10**10), patch(
        'app.telegram_client.AiohttpSession.make_request', return_value=api_message(42, 18),
    ) as api:
        assert send_telegram_interactive_message('42', 'notice', background=True) is None
        observe_chat(TOKEN, 42, 'private', membership={'status': 'member'})
        assert send_telegram_interactive_message('42', 'notice', background=True) is None
        api.assert_not_called()
        observe_chat(TOKEN, 42, 'private', private_interaction=True)
        assert send_telegram_interactive_message('42', 'notice', background=True) == '18'


def test_alias_and_numeric_group_share_rate_slot_and_topics(apps):
    first, second = apps
    with first.app_context(), patch('app.telegram_limits.time', return_value=100), patch(
        'app.telegram_client.AiohttpSession.make_request', autospec=True,
        side_effect=[{'id': -10042, 'type': 'supergroup'}, api_message(-10042, 17)],
    ) as api:
        assert _telegram_api_post('sendMessage', {'chat_id': '@MyGroup', 'message_thread_id': 7, 'text': 'one'})[0]
        assert api.call_args.args[2].chat_id == '-10042'
    with second.app_context(), patch('app.telegram_limits.time', return_value=100), patch(
        'app.telegram_limits.monotonic', side_effect=[0, 10],
    ), patch('app.telegram_client.AiohttpSession.make_request') as api:
        ok, info = _telegram_api_post('sendMessage', {'chat_id': '-10042', 'message_thread_id': 8, 'text': 'two'})
        assert not ok and info['error'] == 'locally_rate_limited'
        api.assert_not_called()


def test_group_permission_recovers_on_membership_change(apps):
    first, _ = apps
    payload = {'chat_id': '-10042', 'message_id': 12}
    with first.app_context(), patch('app.telegram_client.AiohttpSession.make_request', return_value=True) as api:
        record_telegram_failure(TOKEN, payload, TelegramFailure('permission_denied', 'denied'), method='deleteMessage')
        assert _telegram_api_post('deleteMessage', payload)[1]['error'] == 'permission_denied'
        api.assert_not_called()
        observe_chat(TOKEN, -10042, 'supergroup', old_membership={'status': 'member'},
                     membership={'status': 'administrator', 'can_delete_messages': True})
        assert _telegram_api_post('deleteMessage', payload)[0]
        api.assert_called_once()


def test_foreign_webhook_owner_is_fenced_across_databases(apps):
    first, _ = apps
    independent = create_app({'TESTING': True, 'SQLALCHEMY_DATABASE_URI': 'sqlite:///:memory:'})
    local = 'https://one.example/telegram/webhook?gtt_instance=one'
    foreign = 'https://two.example/telegram/webhook?gtt_instance=two'
    with patch('app.telegram_client.AiohttpSession.make_request', autospec=True,
               side_effect=[{'url': local}, api_message(42, 1), {'url': local}]) as api:
        for app, owner in ((first, local), (independent, foreign)):
            with app.app_context():
                db.create_all()
                ok, info = _telegram_api_post('sendMessage', {'chat_id': '42', 'text': 'one'}, settings={
                    'telegram_bot_token': TOKEN, 'telegram_registered_webhook_owner': owner,
                })
                if owner == local:
                    assert ok
                else:
                    assert not ok and info['error'] == 'webhook_owner_unverified'
        assert [call.args[2].__api_method__ for call in api.call_args_list] == ['getWebhookInfo', 'sendMessage', 'getWebhookInfo']
    with independent.app_context():
        independent.extensions['telegram_rate_engine'].dispose()
        db.engine.dispose()


def test_outbound_suspension_applies_to_messages_and_files(apps):
    first, second = apps
    with first.app_context():
        db.session.add(NotificationConfig(key='telegram_outbound_suspended', value='true'))
        db.session.commit()
    with second.app_context(), patch('app.telegram_client.AiohttpSession.make_request') as api:
        ok, outcome = _telegram_api_post('sendMessage', {'chat_id': '42', 'text': 'test'})
        assert not ok and outcome['error'] == 'suspended'
        assert download_telegram_photo('file') is None
        api.assert_not_called()
