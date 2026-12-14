"""Database-backed rolling listing allowances shared by configured topics."""

from datetime import datetime, timedelta

from sqlalchemy import delete, select, update

from . import db
from . import bst_service as bst
from . import bst_reputation as reputation
from .models import BSTCooldownOverride, BSTCooldownPool, BSTPosting, BSTTopic, BSTVendor


MAX_INTERVAL_MINUTES = 30 * 24 * 60
COOLDOWN_REASON = 'Your listing allowance for this cooldown pool has been used. Wait for an earlier listing to leave the rolling window.'


def reserve(topic, vendor, listing):
    """Record one outcome per logical listing. The caller commits the transaction."""
    # Take a write lock on a stable seller row before reading usage. A row lock
    # covers MySQL/PostgreSQL and the write transaction serializes SQLite.
    db.session.execute(update(BSTVendor).where(BSTVendor.id == vendor.id).values(version=BSTVendor.version))
    db.session.refresh(vendor)
    db.session.refresh(topic)
    if not topic.enabled or not bst.eligible(vendor, topic):
        return 'Current seller approval and required email verification are needed for this topic.'

    listing_key = f'{topic.chat_id}:{listing}'
    existing = db.session.execute(select(BSTPosting).filter_by(
        topic_id=topic.id, listing_key=listing_key).with_for_update()).scalar_one_or_none()
    if existing is not None:
        return None if existing.accepted else COOLDOWN_REASON

    now = datetime.utcnow()
    pool = db.session.execute(select(BSTCooldownPool).filter_by(
        id=topic.cooldown_pool_id, group_id=topic.group_id).with_for_update(read=True)).scalar_one_or_none()
    accepted = True
    if pool:
        allowance, minutes = pool.allowance, pool.interval_minutes
        if pool.rank_benefits:
            count, _ = reputation.reputation(vendor)
            threshold = reputation.current_level(vendor, count)[0]
            ranked_allowance, ranked_minutes = pool.rank_benefits.get(str(threshold), (allowance, minutes))
            allowance, minutes = max(allowance, ranked_allowance), min(minutes, ranked_minutes)
        override = db.session.execute(select(BSTCooldownOverride).filter_by(
            vendor_id=vendor.id, pool_id=pool.id).with_for_update(read=True)).scalar_one_or_none()
        if override and override.allowance is not None and (override.ends_at is None or override.ends_at > now):
            allowance, minutes = override.allowance, override.interval_minutes
        cutoff = now - timedelta(minutes=minutes)
        if override and override.reset_at:
            cutoff = max(cutoff, override.reset_at)
        used = db.session.execute(select(BSTPosting.id).join(BSTTopic, BSTPosting.topic_id == BSTTopic.id).where(
            BSTPosting.vendor_id == vendor.id, BSTPosting.accepted.is_(True),
            BSTPosting.posted_at > cutoff,
            BSTTopic.group_id == topic.group_id, BSTTopic.cooldown_pool_id == pool.id,
        ).limit(allowance).with_for_update(read=True)).all()
        accepted = len(used) < allowance
    db.session.add(BSTPosting(topic_id=topic.id, vendor_id=vendor.id, listing_key=listing_key,
                             posted_at=now, accepted=accepted))
    return None if accepted else COOLDOWN_REASON


def configure(topic, pool_id, name, minutes, allowance, *, uid=None, web_user=None):
    bst.require_manager(topic, uid, web_user, permission='topics')
    name = (name or '').strip()
    pool = None
    if pool_id:
        pool = BSTCooldownPool.query.filter_by(id=pool_id, group_id=topic.group_id).first()
        if pool is None:
            raise bst.BSTError('Choose a cooldown pool in this group.')
    if name:
        if len(name) > 80 or not minutes or not 1 <= minutes <= MAX_INTERVAL_MINUTES or not allowance or not 1 <= allowance <= 100:
            raise bst.BSTError('Enter a pool name up to 80 characters, an interval of 1–43,200 minutes, and 1–100 listings.')
        if pool is None:
            pool = BSTCooldownPool(group_id=topic.group_id)
            db.session.add(pool)
        pool.name, pool.interval_minutes, pool.allowance = name, minutes, allowance
        db.session.flush()
    topic.cooldown_pool_id = pool.id if pool else None
    bst.event(topic, 'cooldown_configure', uid=uid, web_user=web_user, details={
        'pool_id': topic.cooldown_pool_id, 'name': name, 'minutes': minutes, 'allowance': allowance,
    })
    db.session.commit()


def configure_rank_benefits(topic, text, *, uid=None, web_user=None):
    bst.require_manager(topic, uid, web_user, permission='topics')
    pool = BSTCooldownPool.query.filter_by(id=topic.cooldown_pool_id, group_id=topic.group_id).first()
    if pool is None:
        raise bst.BSTError('Assign a cooldown pool before adding rank benefits.')
    thresholds = {entry[0] for entry in reputation.levels(topic.group)}
    benefits = {}
    for line in text.splitlines():
        if not line.strip():
            continue
        try:
            threshold, allowance, minutes = map(int, line.split('|'))
        except ValueError:
            raise bst.BSTError('Enter each benefit as threshold | listings | minutes.') from None
        key = str(threshold)
        if threshold not in thresholds or key in benefits or not (
                pool.allowance <= allowance <= 100 and 1 <= minutes <= pool.interval_minutes):
            raise bst.BSTError('Use a configured rank once. Its limit must allow at least as many listings in no more time than the pool default.')
        benefits[key] = [allowance, minutes]
    pool.rank_benefits = benefits
    bst.event(topic, 'rank_posting_benefits', uid=uid, web_user=web_user,
              details={'pool_id': pool.id, 'rank_benefits': benefits})
    db.session.commit()


def change_seller_allowance(vendor, pool_id, action, reason, allowance, minutes, hours, *, uid=None, web_user=None):
    bst.require_manager(vendor.topic, uid, web_user)
    reason = (reason or '').strip()
    if not reason or len(reason) > 1500:
        raise bst.BSTError('Enter a reason of 1 to 1,500 characters.')
    pool = BSTCooldownPool.query.filter_by(id=pool_id, group_id=vendor.group_id).first()
    if not pool:
        raise bst.BSTError('Choose a cooldown pool in this seller’s group.')
    if action not in {'reset', 'override', 'clear'}:
        raise bst.BSTError('Choose a supported cooldown action.')
    if action == 'override' and not (allowance and 1 <= allowance <= 100 and minutes
                                     and 1 <= minutes <= MAX_INTERVAL_MINUTES and hours and 1 <= hours <= 720):
        raise bst.BSTError('Enter 1–100 listings, 1–43,200 minutes per window, and a duration of 1–720 hours.')
    db.session.execute(update(BSTVendor).where(BSTVendor.id == vendor.id).values(version=BSTVendor.version))
    override = db.session.execute(select(BSTCooldownOverride).filter_by(
        vendor_id=vendor.id, pool_id=pool.id).with_for_update()).scalar_one_or_none()
    if override is None:
        override = BSTCooldownOverride(vendor_id=vendor.id, pool_id=pool.id)
        db.session.add(override)
    if action == 'reset':
        override.reset_at = datetime.utcnow()
    elif action == 'override':
        override.allowance, override.interval_minutes = allowance, minutes
        override.ends_at = datetime.utcnow() + timedelta(hours=hours)
    else:
        override.allowance = override.interval_minutes = override.ends_at = None
    bst.event(vendor.topic, f'cooldown_{action}', vendor, uid, web_user, {
        'pool_id': pool.id, 'reason': reason, 'allowance': allowance, 'minutes': minutes, 'hours': hours,
    })
    db.session.commit()


def prune(now):
    expired = select(BSTPosting.id).where(
        BSTPosting.posted_at <= now - timedelta(minutes=MAX_INTERVAL_MINUTES),
    ).order_by(BSTPosting.posted_at).limit(500)
    # Select the batch first for MySQL, which restricts deletes using a limited
    # subquery on the same table.
    ids = db.session.execute(expired).scalars().all()
    if ids:
        db.session.execute(delete(BSTPosting).where(BSTPosting.id.in_(ids)))
        db.session.commit()
