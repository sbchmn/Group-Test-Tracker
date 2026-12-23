"""Telegram delivery for scoped public result questions."""

from .notifications import send_telegram_interactive_message
from .result_chat import ask, remember, _answer
from .saas import entitlement_enabled
from .telegram_client import TelegramFailure


def current(workflow):
    from .routes import _config_values_map, _telegram_linked_user, _builtin_publicresults_scope_allowed

    config = _config_values_map()
    chat, kind, thread = workflow['chat'], workflow['chat_type'], workflow['thread']
    linked = _telegram_linked_user(workflow['user'], chat if kind == 'private' else None)
    if (config.get('qa_enabled') != 'true' or config.get('builtin_publicresults_enabled', 'true') != 'true'
            or not entitlement_enabled('result_analysis')
            or (config.get('qa_private') == 'true') != workflow['private']
            or (kind == 'private' and not linked) or (linked and not linked.is_active)
            or not _builtin_publicresults_scope_allowed(chat, kind, thread)):
        return False
    if not workflow['lookup']:
        return True
    fresh = _answer(config=config, **workflow['lookup'])
    return (fresh.text == workflow['text'] and fresh.context == workflow['context']
            and [list(link) for link in fresh.links] == workflow['links'])


def _mention(message, username):
    username = (username or '').strip().lstrip('@').casefold()
    raw = (message.get('text') or '').encode('utf-16-le')
    for entity in message.get('entities') or []:
        if entity.get('type') != 'mention':
            continue
        start = 2 * entity['offset']
        end = start + 2 * entity['length']
        if username and raw[start:end].decode('utf-16-le').casefold() == '@' + username:
            return (raw[:start] + raw[end:]).decode('utf-16-le').strip(' ,')
    return None


def handle(message, sender, config, linked_user, choice=None):
    from .routes import _builtin_publicresults_scope_allowed

    chat = message.get('chat') or {}
    chat_id = chat.get('id')
    kind = chat.get('type')
    thread = message.get('message_thread_id')
    user = sender.get('id')
    if (not user or sender.get('is_bot') or kind not in ('private', 'group', 'supergroup')
            or config.get('qa_enabled') != 'true' or config.get('builtin_publicresults_enabled', 'true') != 'true'
            or (kind == 'private' and not linked_user) or (linked_user and not linked_user.is_active)
            or not _builtin_publicresults_scope_allowed(chat_id, kind, thread)):
        return False
    question = _mention(message, config.get('telegram_bot_username')) if not choice else None
    parent = message if choice else message.get('reply_to_message') or {}
    reply = parent.get('ephemeral_message_id') or parent.get('message_id')
    if question is None and not reply:
        return False
    scope = f'tg:{user}:{chat_id}:{thread}'
    answer = ask(scope, f'tg:{user}', question if question is not None else message.get('text', ''),
                 reply, choice, mentioned=question is not None)
    if not answer:
        return False
    keyboard = [[{'text': name[:64], 'callback_data': 'qa:' + value}] for name, value in answer.choices]
    keyboard.extend([{'text': name[:64], 'url': url}] for name, url in answer.links)
    workflow = {
        'kind': 'result_chat', 'scope': scope, 'user': str(user), 'chat': str(chat_id),
        'chat_type': kind, 'thread': thread, 'private': answer.private, 'context': answer.context,
        'lookup': answer.lookup, 'text': answer.text, 'links': [list(link) for link in answer.links],
    }
    try:
        sent = send_telegram_interactive_message(
            chat_id, answer.text, message_thread_id=thread, continuation=workflow, report_deferral=True,
            receiver_user_id=user if answer.private and kind != 'private' else None,
            reply_markup={'inline_keyboard': keyboard} if keyboard else None)
    except TelegramFailure as exc:
        if exc.code == 'deferred':
            return True
        raise
    remember(scope, sent, answer)
    return True
