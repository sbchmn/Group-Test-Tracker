"""Group-scoped operational counts and bounded moderator recovery."""

from datetime import datetime, timedelta

from sqlalchemy import update

from . import db
from . import bst_service as bst
from .models import BSTEvent, BSTMessage, BSTNotice, BSTPosting, BSTSellerStrike, BSTSuspension, BSTTopic, BSTVendor


def diagnostics(topic):
    group_id = topic.group_id
    now = datetime.utcnow()
    messages = BSTMessage.query.join(BSTTopic).filter(BSTTopic.group_id == group_id)
    vendors = BSTVendor.query.filter_by(group_id=group_id)
    notices = BSTNotice.query.join(BSTEvent).join(BSTTopic, BSTEvent.topic_id == BSTTopic.id).filter(
        BSTTopic.group_id == group_id)
    count = {
        'Configured locations': BSTTopic.query.filter_by(group_id=group_id).count(),
        'Enabled locations': BSTTopic.query.filter_by(group_id=group_id, enabled=True).count(),
        'Pending message deletions': messages.filter(BSTMessage.action == 'delete').count(),
        'Failed message deletions': messages.filter(BSTMessage.action == 'failed').count(),
        'Due member-tag updates': vendors.filter(BSTVendor.tag_due_at <= now).count(),
        'Manual tag conflicts': vendors.filter(BSTVendor.tag_sync_status == 'manual_conflict').count(),
        'Tag failures': vendors.filter(BSTVendor.tag_sync_status.notin_(['pending', 'synced', 'manual_conflict'])).count(),
        'Pending notices': notices.filter(BSTNotice.complete.is_(False)).count(),
        'Failed notices': notices.filter(BSTNotice.delivery_error.is_not(None)).count(),
        'Denied listing reservations in the last day': BSTPosting.query.join(BSTTopic).filter(
            BSTTopic.group_id == group_id, BSTPosting.accepted.is_(False),
            BSTPosting.posted_at >= now - timedelta(days=1)).count(),
        'Expiring suspensions': BSTSuspension.query.join(BSTVendor).filter(
            BSTVendor.group_id == group_id, BSTSuspension.lifted_at.is_(None), BSTSuspension.ends_at > now).count(),
        'Expiring strikes': BSTSellerStrike.query.join(BSTVendor).filter(
            BSTVendor.group_id == group_id, BSTSellerStrike.removed_at.is_(None), BSTSellerStrike.expires_at > now).count(),
        'Unresolved migrated applications': vendors.filter(
            BSTVendor.status == 'pending', BSTVendor.reason.like('Previous topic records disagree.%')).count(),
    }
    rights, outcome = bst.bot_permissions(topic.chat_id)
    if rights is None:
        permissions = f'Telegram permissions unverified ({outcome.code})'
    else:
        delete = 'Delete Messages verified' if 'can_delete_messages' in rights else 'Delete Messages permission missing'
        tags = 'Manage Tags verified' if 'can_manage_tags' in rights else 'Manage Tags permission missing'
        permissions = f'{delete}. {tags}.'
    return permissions, count


def retry_deletions(topic, *, uid=None, web_user=None):
    source = bst.require_manager(topic, uid, web_user, permission='manage_topics')
    bst.check_bot_permissions(topic.chat_id)
    ids = db.session.query(BSTMessage.id).join(BSTTopic).filter(
        BSTTopic.group_id == topic.group_id, BSTTopic.enabled.is_(True), BSTMessage.action == 'failed',
    ).order_by(BSTMessage.id.desc()).limit(25).all()
    changed = db.session.execute(update(BSTMessage).where(
        BSTMessage.id.in_([ident for ident, in ids]), BSTMessage.action == 'failed',
    ).values(action='delete', attempts=0, due_at=datetime.utcnow()))
    bst.event(topic, 'retry_deletions', uid=uid, web_user=web_user,
              details={'queued': changed.rowcount}, source=source)
    db.session.commit()
    return changed.rowcount
