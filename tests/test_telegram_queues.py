import os
import re
from concurrent.futures import ThreadPoolExecutor
from datetime import datetime, timedelta
from pathlib import Path
from tempfile import TemporaryDirectory
from threading import Barrier
from unittest.mock import patch

import pytest
from sqlalchemy.exc import OperationalError

from app import create_app, db
from app.models import GroupTest, NotificationConfig, RootOutbox, TelegramDelivery, TelegramInbox, TelegramStatusDigestEvent, User
from app.routes import _queue_status_update
from app.telegram_batching import batch_announcement, plain_html
from app.telegram_delivery import add_broadcast, plan_next_digest, process_next_delivery, reconcile_digests, status_targets
from app.telegram_queue import process_next_update, reap
from tests.telegram_fixtures import telegram_update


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
        ]) as telegram, patch('app.telegram_delivery._discord_api_post', return_value=(True, {'id': '5'})) as discord:
            assert process_next_delivery()
            assert process_next_delivery()
            assert process_next_delivery()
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
            discord.assert_called_once()
        assert RootOutbox.query.filter_by(event_key=f'announcement:{event.delivery_key}:0').count() == 1
        reconcile_digests(datetime.utcnow())
        assert event.sent_at is not None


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
