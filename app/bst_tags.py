"""Synchronize managed seller tags through the existing Telegram worker."""

from datetime import datetime, timedelta

from sqlalchemy import case, or_, select, update

from . import db
from . import bst_reputation as reputation
from . import bst_service as bst
from .models import BSTVendor
from .telegram_client import DeliveryOutcome


def desired_tag(vendor):
    if not vendor.group.sync_tags:
        return None, None
    if vendor.suspension_active:
        return 'Suspended', vendor.suspended_until
    if vendor.is_approved and vendor.status != 'revoked':
        count, _ = reputation.reputation(vendor)
        return reputation.current_level(vendor, count)[3] or None, None
    return None, None


def schedule(vendor, *, force=False):
    desired, transition = desired_tag(vendor)
    if not force and desired == vendor.tag_desired and not (vendor.tag_applied and not desired):
        if vendor.tag_sync_status == 'synced' or (vendor.tag_sync_status is None and not desired):
            vendor.tag_due_at = transition
        return
    vendor.tag_desired = desired
    vendor.tag_sync_version += 1
    vendor.tag_sync_status = 'pending'
    vendor.tag_due_at = datetime.utcnow()


def configure(topic, *, uid=None, web_user=None, enabled=None, conflict=None, force=False):
    source = bst.require_manager(topic, uid, web_user, permission='tags')
    if conflict not in {None, 'preserve', 'replace'}:
        raise bst.BSTError('Choose whether to preserve or replace an existing manual tag.')
    if enabled is not None:
        topic.group.sync_tags = enabled
    if conflict:
        topic.group.tag_conflict_policy = conflict
    mark_group(topic.group_id, force=True)
    bst.event(topic, 'tag_resync' if force else 'tag_configuration', uid=uid, web_user=web_user,
              details={'enabled': topic.group.sync_tags, 'conflict': topic.group.tag_conflict_policy}, source=source)
    db.session.commit()


def mark_group(group_id, *, force=False):
    eligible = (BSTVendor.is_approved.is_(True) | BSTVendor.suspended.is_(True) |
                BSTVendor.tag_applied.is_not(None) | BSTVendor.tag_desired.is_not(None) |
                BSTVendor.tag_claim_until.is_not(None))
    values = {'tag_due_at': datetime.utcnow(), 'tag_sync_version': BSTVendor.tag_sync_version + 1}
    if force:
        values['tag_sync_status'] = 'pending'
    db.session.execute(update(BSTVendor).where(BSTVendor.group_id == group_id, eligible).values(**values))


def _next_due(outcome, now, transition):
    if outcome.deferred or outcome.uncertain:
        return now + timedelta(seconds=max(60, outcome.retry_after or 0))
    return transition


def _sync(vendor, desired, transition, generation, now, permissions):
    if not desired and not vendor.tag_applied:
        return None, vendor.tag_confirmed, 'synced', transition
    if vendor.tag_sync_status == 'synced' and desired == vendor.tag_confirmed:
        return vendor.tag_applied, vendor.tag_confirmed, 'synced', transition

    chat_id = vendor.group.chat_id
    if chat_id not in permissions:
        permissions[chat_id] = bst.bot_permissions(chat_id)
    rights, outcome = permissions[chat_id]
    if rights is None:
        return vendor.tag_applied, vendor.tag_confirmed, outcome.code, _next_due(outcome, now, transition)
    if 'can_manage_tags' not in rights:
        return vendor.tag_applied, vendor.tag_confirmed, 'permission_denied', transition

    payload = {'chat_id': chat_id, 'user_id': int(vendor.telegram_user_id)}
    ok, response = bst._telegram_api_post('getChatMember', payload)
    member = response.get('result') if ok else None
    if not isinstance(member, dict):
        outcome = DeliveryOutcome(False, 'seller_membership_unverified') if ok else DeliveryOutcome.from_response(ok, response)
        return vendor.tag_applied, vendor.tag_confirmed, outcome.code, _next_due(outcome, now, transition)
    if member.get('status') != 'member' and not (member.get('status') == 'restricted' and member.get('is_member')):
        return vendor.tag_applied, None, 'ineligible_member', transition
    current = member.get('tag') or None
    if current and current not in {vendor.tag_applied, desired} and (
            not desired or vendor.group.tag_conflict_policy != 'replace'):
        return None, current, 'manual_conflict', transition
    if current == desired:
        return vendor.tag_applied, current, 'synced', transition

    current_version = db.session.execute(select(BSTVendor.tag_sync_version).where(
        BSTVendor.id == vendor.id).with_for_update(read=True)).scalar_one()
    db.session.commit()
    if current_version != generation:
        return vendor.tag_applied, current, 'superseded', now
    ok, response = bst._telegram_api_post('setChatMemberTag', {**payload, 'tag': desired or ''})
    if ok:
        return desired, desired, 'synced', transition
    outcome = DeliveryOutcome.from_response(ok, response)
    return vendor.tag_applied, current, outcome.code, _next_due(outcome, now, transition)


def maintain_tags():
    now = datetime.utcnow()
    available = or_(BSTVendor.tag_claim_until.is_(None), BSTVendor.tag_claim_until <= now)
    batch = db.session.query(BSTVendor.id, BSTVendor.tag_due_at).filter(
        BSTVendor.tag_due_at <= now, available).order_by(BSTVendor.tag_due_at).limit(5).all()
    permissions = {}
    for vendor_id, due_at in batch:
        lease = datetime.utcnow().replace(microsecond=0) + timedelta(minutes=2)
        claim = db.session.execute(update(BSTVendor).where(
            BSTVendor.id == vendor_id, BSTVendor.tag_due_at == due_at, available,
        ).values(tag_claim_until=lease))
        db.session.commit()
        if not claim.rowcount:
            continue
        vendor = db.session.get(BSTVendor, vendor_id)
        desired, transition = desired_tag(vendor)
        generation = vendor.tag_sync_version
        vendor.tag_desired = desired
        db.session.commit()
        tag, confirmed, status, next_due = _sync(vendor, desired, transition, generation, now, permissions)
        current = BSTVendor.tag_sync_version == generation
        db.session.execute(update(BSTVendor).where(
            BSTVendor.id == vendor_id, BSTVendor.tag_claim_until == lease,
        ).values(tag_applied=tag, tag_claim_until=None,
                 tag_confirmed=confirmed,
                 tag_synced_at=datetime.utcnow() if status == 'synced' else BSTVendor.tag_synced_at,
                 tag_sync_status=case((current, status), else_='pending'),
                 tag_due_at=case((current, next_due), else_=BSTVendor.tag_due_at)))
        if status not in {'synced', 'manual_conflict', 'superseded'}:
            bst.append_notification_log(f'bst: tag sync group={vendor.group_id} category={status}')
        db.session.commit()
