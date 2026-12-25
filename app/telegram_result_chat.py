"""Telegram delivery for scoped public result questions."""

from .notifications import send_telegram_interactive_message
from .result_chat import ask, remember, _answer
from .saas import entitlement_enabled
from .telegram_client import TelegramFailure


def _allowed(config, chat, kind, thread, linked):
    from .routes import _builtin_publicresults_scope_allowed

    return (config.get('qa_enabled') == 'true'
            and config.get('builtin_publicresults_enabled', 'true') == 'true'
            and entitlement_enabled('result_analysis')
            and (kind != 'private' or linked is not None)
            and (linked is None or linked.is_active)
            and _builtin_publicresults_scope_allowed(chat, kind, thread))


def current(workflow):
    from .routes import _config_values_map, _telegram_linked_user

    config = _config_values_map()
    chat, kind, thread = workflow['chat'], workflow['chat_type'], workflow['thread']
    linked = _telegram_linked_user(workflow['user'], chat if kind == 'private' else None)
    if (not _allowed(config, chat, kind, thread, linked)
            or (config.get('qa_private') == 'true' and not workflow['private'])):
        return False
    if not workflow['lookup']:
        return True
    if 'fact_digest' in workflow['lookup']:
        from .bot_facts import digest, notes_for

        query = workflow['lookup']['query']
        return digest(notes_for(query['facts'])) == workflow['lookup']['fact_digest']
    lookup = dict(workflow['lookup'])
    report_digest = lookup.pop('report_digest', None)
    composed = lookup.pop('composed_digest', None)
    fresh = _answer(config=config, **lookup)
    if report_digest:
        from .report_answer import digest, evidence

        sources = workflow['context'].get('report_sources')
        if sources:
            fresh.context['report_sources'] = sources
        valid_text = (digest(workflow['text']) == composed if composed
                      else workflow['text'].endswith('\n\n' + fresh.text))
        return (valid_text and fresh.context == workflow['context']
                and [list(link) for link in fresh.links] == workflow['links']
                and digest(evidence(fresh)) == report_digest)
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
    chat = message.get('chat') or {}
    chat_id = chat.get('id')
    kind = chat.get('type')
    thread = message.get('message_thread_id')
    user = sender.get('id')
    if (not user or sender.get('is_bot') or message.get('sender_chat')
            or kind not in ('private', 'group', 'supergroup')
            or not _allowed(config, chat_id, kind, thread, linked_user)):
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
    # An ephemeral question or reply must never cause a public response.
    if message.get('ephemeral_message_id') or parent.get('ephemeral_message_id'):
        answer.private = True
    keyboard = [[{'text': name[:64], 'callback_data': 'qa:' + value}] for name, value in answer.choices]
    keyboard.extend([{'text': name[:64], 'url': url}] for name, url in answer.links)
    workflow = {
        'kind': 'result_chat', 'scope': scope, 'user': str(user), 'chat': str(chat_id),
        'chat_type': kind, 'thread': thread, 'private': answer.private, 'context': answer.context,
        'memory_minutes': answer.memory_minutes, 'lookup': answer.lookup, 'text': answer.text, 'links': [list(link) for link in answer.links],
    }
    body = answer.text
    if answer.debug:
        workflow['reply_debug'] = True
        body += '\n\n' + answer.debug
    try:
        sent = send_telegram_interactive_message(
            chat_id, body, message_thread_id=thread, continuation=workflow, report_deferral=True,
            receiver_user_id=user if answer.private and kind != 'private' else None,
            reply_markup={'inline_keyboard': keyboard} if keyboard else None)
    except TelegramFailure as exc:
        if exc.code == 'deferred':
            return True
        raise
    remember(scope, sent, answer)
    return True
