"""Migrate configured numeric destinations after a confirmed Telegram migration."""

import re

from flask import current_app

from . import db
from .models import BSTGroup, BSTMessage, BSTTopic, NotificationConfig, TelegramCommandTemplate
from .telegram_limits import configured_chat_moves


_CHAT_SETTINGS = {
    'telegram_status_chat_id', 'telegram_coa_review_chat_id',
    'builtin_submitcoa_allowed_chat_ids', 'builtin_submitcoa_watch_chat_ids',
    'builtin_publicresults_allowed_chat_ids', 'builtin_testing_allowed_chat_ids',
}


def migrate_configured_chat(old, new):
    old, new = str(old), str(new)
    if not (re.fullmatch(r'-[1-9][0-9]*', old) and re.fullmatch(r'-100[0-9]+', new)) or old == new:
        return
    for row in NotificationConfig.query.filter(NotificationConfig.key.in_(_CHAT_SETTINGS)):
        if not row.value:
            continue
        if row.key.endswith('_ids'):
            parts = re.split(r'([,\s]+)', row.value)
            row.value = ''.join(new if part == old else part for part in parts)
        elif row.value == old or (row.key == 'telegram_status_chat_id' and row.value.startswith(old + '_')):
            row.value = new + row.value[len(old):]
    for template in TelegramCommandTemplate.query.filter(TelegramCommandTemplate.allowed_chat_ids.contains(old)):
        parts = re.split(r'([,\s]+)', template.allowed_chat_ids)
        template.allowed_chat_ids = ''.join(new if part == old else part for part in parts)
    group = BSTGroup.query.filter_by(chat_id=old).first()
    if group and BSTGroup.query.filter_by(chat_id=new).first():
        current_app.logger.warning('Telegram chat migration requires resolving a BST group configuration conflict')
    elif group:
        group.chat_id = new
        for topic in BSTTopic.query.filter_by(group_id=group.id):
            # Pending moderation tasks refer to messages in the old chat.
            removed = BSTMessage.query.filter_by(topic_id=topic.id).delete(synchronize_session=False)
            if removed:
                current_app.logger.warning('Discarded %s BST message tasks tied to the old Telegram chat', removed)
            topic.chat_id = new
    db.session.commit()


def reconcile_configured_chats(token):
    # Telegram may report a migration in an API response before (or without)
    # a service update. Apply mappings without committing the API caller's work.
    values = [value for value, in db.session.query(NotificationConfig.value).filter(
        NotificationConfig.key.in_(_CHAT_SETTINGS),
    )]
    values += [value for value, in db.session.query(TelegramCommandTemplate.allowed_chat_ids)]
    values += [value for value, in db.session.query(BSTTopic.chat_id)]
    candidates = {part.split('_', 1)[0] for value in values for part in re.split(r'[,\s]+', value or '')
                  if re.fullmatch(r'-[1-9][0-9]*(?:_[0-9]+)?', part)}
    for old, new in configured_chat_moves(token, candidates).items():
        migrate_configured_chat(old, new)
