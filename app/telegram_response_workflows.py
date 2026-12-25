"""Persist known workflow message IDs after a confirmed deferred response."""

from datetime import datetime, timedelta

from . import db
from .models import (
    BSTConversation, BSTEvent, BSTMessage, BSTTopic, BotCommandMessage, GroupTest, Participation, PublicResult,
    ResultAnalysisRun, TelegramInteraction, TelegramCommandTemplate, User,
)


def response_is_current(workflow):
    kind = workflow.get('kind')
    if kind == 'coa_editor_input':
        interaction = db.session.get(TelegramInteraction, workflow['editor'])
        context = (interaction.context_json or {}) if interaction else {}
        return bool(interaction and interaction.closed_at is None and interaction.expires_at > datetime.utcnow()
                    and context.get('input') and context.get('input_revision') == workflow['revision'])
    if kind == 'coa_editor_review':
        draft = db.session.get(PublicResult, workflow['draft'])
        return bool(draft and draft.publication_status == 'coa_review')
    if kind == 'coa_editor':
        user = db.session.get(User, workflow['actor'])
        context = workflow['context']
        if not user or not user.is_active:
            return False
        if context.get('review'):
            draft = db.session.get(PublicResult, context['draft'])
            if not (user.is_admin and draft and draft.publication_status == 'coa_review'):
                return False
            open_card = TelegramInteraction.query.filter_by(
                kind='coa_editor', chat_id=workflow['chat'], thread_id=workflow['thread'],
                telegram_user_id=workflow['user'], closed_at=None,
            ).filter(TelegramInteraction.expires_at > datetime.utcnow(),
                     TelegramInteraction.context_json['draft'].as_integer() == draft.id).first()
            return open_card is None
        entry = db.session.get(TelegramInteraction, context['entry'])
        return bool(entry and entry.closed_at is None and entry.expires_at > datetime.utcnow())
    if kind == 'bst_admin_notice' or (kind == 'bst_prompt' and 'permission' in workflow):
        from .bst_service import can_manage

        topic = db.session.get(BSTTopic, workflow['topic'])
        if not topic or topic.group_id != workflow['group'] or not can_manage(
                workflow['user'], topic.chat_id, permission=workflow['permission']):
            return False
        if kind == 'bst_admin_notice':
            return True
    if kind == 'result_chat':
        from .telegram_result_chat import current
        return current(workflow)
    if kind == 'interaction_edit':
        interaction = db.session.get(TelegramInteraction, workflow['id'])
        return bool(interaction and interaction.closed_at is None and interaction.expires_at > datetime.utcnow())
    if kind == 'bst_prompt':
        conversation = db.session.get(BSTConversation, workflow['user'])
        return bool(conversation and conversation.expires_at > datetime.utcnow()
                    and conversation.state == workflow['state'])
    if kind in {'bst_reminder', 'bst_private_reminder', 'bst_command_reminder', 'bst_onboarding', 'bst_pin'}:
        topic = db.session.get(BSTTopic, workflow['topic'])
        requires_enabled = kind in {'bst_reminder', 'bst_private_reminder'}
        if not (topic and (topic.enabled or not requires_enabled) and topic.chat_id == workflow['chat']
                and ('thread' not in workflow or topic.thread_id == workflow['thread'])):
            return False
        if kind in {'bst_pin', 'bst_onboarding'}:
            from .bst_service import can_manage
            uid = workflow.get('user')
            if not uid and kind == 'bst_pin':
                item = db.session.get(BSTEvent, workflow['event'])
                uid = item.actor_telegram_id if item else None
            return can_manage(uid, topic.chat_id, permission='manage_topics')
        return True
    if kind in {'coa_review', 'coa_review_prompt'}:
        run = db.session.get(ResultAnalysisRun, workflow['run'])
        result = run.public_result if run else None
        prompt_current = (kind == 'coa_review' or (result and result.review_message_id == workflow['menu']
                          and (result.review_state_json or {}).get(workflow['prompt']) == workflow['previous']))
        return bool(result and run.status == 'needs_review' and result.publication_status == 'needs_review'
                    and prompt_current)
    if kind == 'coa_confirmation':
        result = db.session.get(PublicResult, workflow['result'])
        return bool(result and result.publication_status in {'queued', 'needs_review'})
    if kind == 'custom_command':
        template = db.session.get(TelegramCommandTemplate, workflow['template'])
        return bool(template and template.response_image_key == workflow.get('image_key'))
    if kind == 'personal':
        from .notifications import telegram_private_destination
        user = db.session.get(User, workflow['user'])
        if not user or user.notification_channel != 'telegram' or telegram_private_destination(user) != workflow['chat']:
            return False
        if (test_id := workflow.get('group_test_id')) is None:
            return True
        test = db.session.get(GroupTest, test_id)
        return bool(user.receive_group_test_notifications and test and test.can_user_see(user)
                    and Participation.query.filter_by(group_test_id=test_id, user_id=user.id, approved=True,
                                                      denied=False).first())
    return kind in {None, 'plain', 'coa_prompt', 'publicresults'}


def track_interaction(workflow, chat, message_id):
    now = datetime.utcnow()
    if workflow.get('ephemeral'):
        TelegramInteraction.query.filter_by(
            chat_id=chat, telegram_user_id=workflow['user'],
            bot_message_id=message_id, is_ephemeral=True,
        ).update({'menu_deleted': True, 'closed_at': now}, synchronize_session=False)
    interaction = TelegramInteraction(
        kind=workflow['kind'], chat_id=chat, thread_id=workflow['thread'],
        telegram_user_id=workflow['user'], bot_message_id=message_id,
        command_message_id=workflow['command'], is_ephemeral=workflow.get('ephemeral', False),
        command_is_ephemeral=workflow.get('command_ephemeral', False),
        expires_at=now + timedelta(seconds=workflow['timeout']),
    )
    db.session.add(interaction)
    db.session.flush()
    return interaction


def complete_response(workflow, args, message_id, result):
    kind = workflow['kind']
    if kind == 'result_chat':
        from .result_chat import Answer, remember
        remember(workflow['scope'], message_id, Answer(workflow['text'], context=workflow['context'], private=workflow['private'],
                memory_minutes=workflow.get('memory_minutes', 15)), commit=False)
        return
    if kind in {'personal', 'plain', 'interaction_edit', 'bst_private_reminder', 'bst_admin_notice'}:
        return
    if kind == 'bst_pin':
        event = db.session.get(BSTEvent, workflow['event'])
        if event is not None:
            event.details = dict(event.details, pinned=True)
        return
    chat = str((result.get('chat') or {}).get('id') or args['chat_id'])
    if kind in {'publicresults', 'coa_prompt'}:
        track_interaction(workflow, chat, message_id)
        return
    if not response_is_current(workflow):
        if message_id is not None:
            from .telegram_interactions import queue_message_cleanup
            receiver = (args.get('ephemeral_message_parameters') or {}).get('receiver_user_id')
            queue_message_cleanup(chat, message_id, commit=False, receiver_user_id=receiver)
        return
    if kind == 'coa_editor':
        from .telegram_coa_editor import finish_opening

        finish_opening(workflow, chat, message_id, queued=True)
    elif kind == 'coa_editor_input':
        from .telegram_coa_editor import record_input_prompt

        record_input_prompt(workflow, chat, message_id)
    elif kind == 'coa_editor_review':
        from .telegram_coa_editor import record_review_notice

        record_review_notice(workflow['draft'], chat, args.get('message_thread_id'), message_id)
    elif kind == 'bst_prompt':
        conversation = db.session.get(BSTConversation, workflow['user'])
        if message_id is not None:
            conversation.state = dict(conversation.state, prompt_message_id=message_id)
    elif kind in {'bst_reminder', 'bst_command_reminder'}:
        db.session.add(BSTMessage(topic_id=workflow['topic'], message_id=message_id,
                                  telegram_user_id=workflow['user'], action='reminder',
                                  due_at=datetime.utcnow() + timedelta(seconds=60)))
    elif kind == 'bst_onboarding':
        from .telegram_responses import enqueue_response
        record_onboarding(db.session.get(BSTTopic, workflow['topic']), message_id, workflow['user'], workflow['pin'],
                          enqueue_response)
    elif kind == 'custom_command':
        db.session.add(BotCommandMessage(command_template_id=workflow['template'], provider='telegram',
                                        chat_id=chat, message_id=message_id))
    else:
        if kind == 'coa_confirmation':
            owner = db.session.get(PublicResult, workflow['result'])
            state = dict(owner.review_state_json or {})
            field = 'submission_messages'
        else:
            owner = db.session.get(ResultAnalysisRun, workflow['run']).public_result
            state = dict(owner.review_state_json or {})
            field = 'messages'
            if kind == 'coa_review':
                owner.review_message_id = message_id
                state.update(review_chat_id=chat, review_thread_id=args.get('message_thread_id'))
            elif workflow['prompt']:
                prompt = workflow['prompt']
                state[prompt] = (dict(message_id=message_id, finding_id=workflow['finding'])
                                 if 'finding' in workflow else message_id)
        state[field] = list(dict.fromkeys([*state.get(field, []), message_id]))
        owner.review_state_json = state


def record_onboarding(topic, message_id, uid, pin, enqueue):
    from .bst_service import event

    record = event(topic, 'onboarding', uid=uid, details={'message_id': message_id, 'pinned': False})
    if not pin:
        return True
    return enqueue('pinChatMessage', {
        'chat_id': str(topic.chat_id), 'message_id': int(message_id), 'disable_notification': True,
    }, continuation={'kind': 'bst_pin', 'topic': topic.id, 'chat': str(topic.chat_id),
                     'thread': topic.thread_id, 'event': record.id, 'user': uid})
