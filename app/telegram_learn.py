"""Explicit group teaching with one temporary status and no conversation capture."""

from . import db
from .bot_facts import manage
from .bst_service import is_native_admin
from .notifications import edit_telegram_message, send_telegram_interactive_message
from .telegram_interactions import queue_message_cleanup
from .telegram_response_workflows import track_interaction


def learn_input(message, args):
    reply = message.get('reply_to_message')
    if args or not reply or reply.get('forum_topic_created'):
        return args, False
    return reply.get('text') or reply.get('caption') or '', True


def group_learn(chat, thread, sender, command_id, instruction, source):
    status = send_telegram_interactive_message(
        chat,
        'Checking public fact…',
        message_thread_id=thread,
        reply_to_message_id=command_id,
    )
    if not status:
        queue_message_cleanup(chat, command_id)
        return
    interaction = track_interaction(
        {
            'kind': 'learn',
            'thread': str(thread or ''),
            'user': sender,
            'command': str(command_id),
            'timeout': 30,
        },
        chat,
        status,
    )
    db.session.commit()
    response = manage(
        'tg', sender, instruction, source=source, check_group_admin=lambda: is_native_admin(sender, chat)
    )
    edit_telegram_message(chat, status, response, interaction=interaction)
    db.session.commit()
