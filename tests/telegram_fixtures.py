"""Expand compact workflow fixtures into realistic Telegram webhook updates."""

from copy import deepcopy
from itertools import count

from aiogram.types import Message
from flask.testing import FlaskClient


_update_ids = count(100_000)


def _user(user):
    user.setdefault('id', 900 if user.get('is_bot') else 42)
    user.setdefault('is_bot', False)
    user.setdefault('first_name', 'Fixture')


def message_fixture(message, chat=None):
    message.setdefault('message_id', 0 if message.get('ephemeral_message_id') else 123)
    message.setdefault('date', 1_767_225_600)
    message.setdefault('chat', chat or {'id': 42, 'type': 'private'})
    if 'type' not in message['chat']:
        message['chat']['type'] = 'supergroup' if str(message['chat']['id']).startswith('-') else 'private'
    if isinstance(message.get('from'), dict):
        _user(message['from'])
    if isinstance(message.get('reply_to_message'), dict):
        message_fixture(message['reply_to_message'], message['chat'])
    if isinstance(message.get('document'), dict):
        message['document'].setdefault('file_unique_id', 'document')
    if isinstance(message.get('animation'), dict):
        message['animation'].setdefault('file_unique_id', 'animation')
        message['animation'].setdefault('width', 1)
        message['animation'].setdefault('height', 1)
        message['animation'].setdefault('duration', 1)
    for photo in message.get('photo') or []:
        photo.setdefault('file_unique_id', 'photo')
        photo.setdefault('width', 1)
        photo.setdefault('height', 1)
    return message


def api_message(chat_id, message_id=1):
    chat_id = int(chat_id)
    return Message.model_validate(message_fixture({
        'message_id': message_id,
        'chat': {'id': chat_id, 'type': 'private' if chat_id > 0 else 'supergroup'},
    }))


def telegram_update(payload):
    update = deepcopy(payload)
    update.setdefault('update_id', next(_update_ids))
    for field in ('message', 'channel_post', 'edited_message', 'edited_channel_post'):
        if isinstance(update.get(field), dict):
            message_fixture(update[field])
    callback = update.get('callback_query')
    if isinstance(callback, dict):
        callback.setdefault('id', 'callback')
        callback.setdefault('chat_instance', 'fixture')
        _user(callback.setdefault('from', {}))
        if isinstance(callback.get('message'), dict):
            message_fixture(callback['message'])
    return update


class TelegramWorkflowClient(FlaskClient):
    """Run the worker tick for workflow tests; ingress tests use a plain client."""

    def post(self, path, *args, **kwargs):
        response = super().post(path, *args, **kwargs)
        if path == '/telegram/webhook' and response.status_code == 200:
            from app.telegram_queue import process_next_update
            from app.telegram_responses import process_next_response

            with self.application.app_context():
                process_next_update()
                while process_next_response():
                    pass
        return response
