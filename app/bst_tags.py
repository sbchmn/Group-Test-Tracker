"""Synchronize managed seller tags through the existing Telegram worker."""

from datetime import datetime, timedelta

from sqlalchemy import case, or_, update

from . import db
from . import bst_reputation as reputation
from . import bst_service as bst
from .models import BSTVendor
from .telegram_client import DeliveryOutcome


def _sync(vendor, now, permissions):
    desired = None
    due = None
    if vendor.group.sync_tags:
        if vendor.suspension_active:
            desired = 'Suspended'
            due = vendor.suspended_until
        elif vendor.is_approved:
            count, _ = reputation.reputation(vendor)
            desired = reputation.current_level(vendor, count)[3] or None
    if not desired and not vendor.tag_applied:
        return None, due

    chat_id = vendor.group.chat_id
    if chat_id not in permissions:
        ok, response = bst._telegram_api_post('getMe', {})
        identity = response.get('result') if ok else None
        bot_id = identity.get('id') if isinstance(identity, dict) else None
        allowed = False
        if bot_id:
            ok, response = bst._telegram_api_post('getChatMember', {'chat_id': chat_id, 'user_id': bot_id})
            rights = response.get('result') if ok else None
            allowed = isinstance(rights, dict) and (rights.get('status') == 'creator' or (
                rights.get('status') == 'administrator' and rights.get('can_manage_tags') is True))
        permissions[chat_id] = allowed
    if not permissions[chat_id]:
        return vendor.tag_applied, now + timedelta(hours=1)

    payload = {'chat_id': chat_id, 'user_id': int(vendor.telegram_user_id)}
    ok, response = bst._telegram_api_post('getChatMember', payload)
    member = response.get('result') if ok else None
    if not isinstance(member, dict):
        outcome = DeliveryOutcome.from_response(ok, response)
        return vendor.tag_applied, now + timedelta(seconds=max(60, outcome.retry_after or 0))
    if member.get('status') != 'member' and not (member.get('status') == 'restricted' and member.get('is_member')):
        return vendor.tag_applied, now + timedelta(hours=24)
    current = member.get('tag') or None
    if current and current not in {vendor.tag_applied, desired}:
        # Preserve a tag set manually by the group or the member.
        return None, due
    if current == desired:
        return vendor.tag_applied, due

    ok, response = bst._telegram_api_post('setChatMemberTag', {**payload, 'tag': desired or ''})
    if ok:
        return desired, due
    outcome = DeliveryOutcome.from_response(ok, response)
    delay = max(60, outcome.retry_after or 0) if outcome.deferred or outcome.uncertain else 3600
    return vendor.tag_applied, now + timedelta(seconds=delay)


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
        tag, next_due = _sync(vendor, now, permissions)
        db.session.execute(update(BSTVendor).where(
            BSTVendor.id == vendor_id, BSTVendor.tag_claim_until == lease,
        ).values(tag_applied=tag, tag_claim_until=None,
                 tag_due_at=case((BSTVendor.tag_due_at == due_at, next_due), else_=BSTVendor.tag_due_at)))
        db.session.commit()
