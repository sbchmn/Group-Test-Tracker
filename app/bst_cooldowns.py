"""Database-backed rolling listing allowances shared by configured topics."""

from dataclasses import dataclass
from datetime import datetime, timedelta
from hashlib import sha256
import json
from math import ceil

from sqlalchemy import and_, or_, select, update

from . import db
from . import bst_service as bst
from . import bst_reputation as reputation
from .models import BSTCooldownDeparture, BSTCooldownOverride, BSTCooldownPool, BSTGroup, BSTPosting, BSTTopic, BSTVendor


MAX_INTERVAL_MINUTES = 30 * 24 * 60
COOLDOWN_REASON = 'Your listing allowance for this cooldown pool has been used.'
REJECTED_LISTING = 'This listing was previously rejected. Submit a new listing once you are eligible.'


@dataclass(frozen=True)
class PostingEligibility:
    pool: BSTCooldownPool | None = None
    standard: tuple[int, int] | None = None
    ranked: tuple[int, int] | None = None
    override: BSTCooldownOverride | None = None
    remaining: int | None = None
    next_at: datetime | None = None
    restriction: str | None = None

    @property
    def rejection(self):
        if self.restriction:
            return self.restriction
        if self.remaining == 0:
            return f'{COOLDOWN_REASON} Next listing: {self.next_at:%Y-%m-%d %H:%M:%S} UTC.'
        return None


def posting_eligibility(topic, vendor, *, now=None, lock=False):
    """Evaluate the same policy for a seller's preview and a locked reservation."""
    now = now or datetime.utcnow()
    if not topic.enabled or vendor is None or vendor.group_id != topic.group_id:
        return PostingEligibility(restriction='This selling location is unavailable.')
    restriction = None
    if vendor.suspension_active:
        restriction = 'Your selling privileges are suspended in this group.'
    elif not vendor.is_approved or vendor.status == 'revoked':
        restriction = 'Current group seller approval is required.'
    elif not bst.eligible(vendor, topic):
        restriction = 'Verify your approved email before posting here.'

    def read(query):
        return db.session.execute(query.with_for_update(read=True) if lock else query)

    pool = read(select(BSTCooldownPool).filter_by(
        id=topic.cooldown_pool_id, group_id=topic.group_id)).scalar_one_or_none()
    if pool is None:
        return PostingEligibility(restriction=restriction)
    standard = pool.allowance, pool.interval_minutes
    ranked = standard
    if pool.rank_benefits:
        count, _ = reputation.reputation(vendor)
        threshold = reputation.current_level(vendor, count)[0]
        limit, minutes = pool.rank_benefits.get(str(threshold), standard)
        ranked = max(limit, standard[0]), min(minutes, standard[1])
    override = read(select(BSTCooldownOverride).filter_by(vendor_id=vendor.id, pool_id=pool.id)).scalar_one_or_none()
    active = override if override and override.allowance is not None and (
        override.ends_at is None or override.ends_at > now) else None

    def availability(at, allowance, minutes):
        window = timedelta(minutes=minutes)
        cutoff = at - window
        if override and override.reset_at:
            cutoff = max(cutoff, override.reset_at)
        usage = select(BSTPosting.posted_at).join(BSTTopic, BSTPosting.topic_id == BSTTopic.id).outerjoin(
            BSTCooldownDeparture, and_(BSTCooldownDeparture.group_id == BSTPosting.group_id,
                                       BSTCooldownDeparture.topic_id == BSTPosting.topic_id,
                                       BSTCooldownDeparture.pool_id == pool.id)
        ).where(
            BSTPosting.group_id == topic.group_id, BSTPosting.vendor_id == vendor.id,
            BSTPosting.accepted.is_(True), BSTPosting.posted_at > cutoff, BSTPosting.posted_at <= at,
            or_(BSTTopic.cooldown_pool_id == pool.id, BSTPosting.posted_at <= BSTCooldownDeparture.through_at),
        ).order_by(BSTPosting.posted_at.desc(), BSTPosting.id.desc()).limit(allowance)
        if lock:
            usage = usage.with_for_update(read=True, of=BSTPosting)
        used = db.session.execute(usage).scalars().all()
        remaining = allowance - len(used)
        return remaining, used[-1] + window if remaining == 0 else None

    remaining, next_at = availability(now, active.allowance, active.interval_minutes) if active else availability(now, *ranked)
    if next_at and active and active.ends_at and active.ends_at <= next_at:
        _, next_after_override = availability(active.ends_at, *ranked)
        next_at = next_after_override or active.ends_at
    return PostingEligibility(pool, standard, ranked, active, remaining, next_at, restriction)


def describe_eligibility(topic, vendor):
    now = datetime.utcnow()
    result = posting_eligibility(topic, vendor, now=now)
    if result.pool is None:
        return result.restriction or 'This selling location has no posting cooldown.'
    names = db.session.execute(select(BSTTopic.name).filter_by(
        group_id=topic.group_id, cooldown_pool_id=result.pool.id, enabled=True).order_by(BSTTopic.name).limit(21)).scalars().all()
    lines = [f'Cooldown pool: {result.pool.name}', f'Locations: {", ".join(names[:20])}{" and more" if len(names) > 20 else ""}',
             f'Standard: {result.standard[0]} listings per {result.standard[1]} minutes',
             f'Rank allowance: {result.ranked[0]} listings per {result.ranked[1]} minutes']
    if result.override:
        override = result.override
        expiry = f' until {override.ends_at:%Y-%m-%d %H:%M} UTC' if override.ends_at else ''
        lines.append(f'Active override: {override.allowance} listings per {override.interval_minutes} minutes{expiry}')
    lines.append(f'Remaining: {result.remaining}')
    if result.restriction:
        lines.append(result.restriction)
    if result.next_at:
        minutes = max(1, ceil((result.next_at - now).total_seconds() / 60))
        hours, minutes = divmod(minutes, 60)
        wait = f'{hours}h {minutes}m' if hours else f'{minutes}m'
        lines.append(f'Next listing: {result.next_at:%Y-%m-%d %H:%M:%S} UTC (about {wait})')
    elif not result.restriction:
        lines.append('You can post now if your listing meets the location rules.')
    return '\n'.join(lines)


def reserve(topic, vendor, listing):
    """Record one outcome per logical listing. The caller commits the transaction."""
    db.session.execute(select(BSTGroup.id).where(BSTGroup.id == topic.group_id).with_for_update(read=True))
    # Take a write lock on a stable seller row before reading usage. A row lock
    # covers MySQL/PostgreSQL and the write transaction serializes SQLite.
    db.session.execute(update(BSTVendor).where(BSTVendor.id == vendor.id).values(version=BSTVendor.version))
    db.session.refresh(vendor)
    db.session.refresh(topic, with_for_update={'read': True})
    if vendor.group_id != topic.group_id:
        return 'This selling location is unavailable.'

    listing_key = f'{topic.chat_id}:{listing}'
    existing = db.session.execute(select(BSTPosting).filter_by(
        topic_id=topic.id, listing_key=listing_key).with_for_update()).scalar_one_or_none()
    if existing is not None:
        if existing.vendor_id != vendor.id or not existing.accepted:
            return REJECTED_LISTING
        return None if topic.enabled and bst.eligible(vendor, topic) else posting_eligibility(topic, vendor).restriction

    now = datetime.utcnow()
    reason = posting_eligibility(topic, vendor, now=now, lock=True).rejection
    db.session.add(BSTPosting(group_id=topic.group_id, topic_id=topic.id, vendor_id=vendor.id, listing_key=listing_key,
                             posted_at=now, accepted=reason is None))
    return reason


@dataclass(frozen=True)
class CooldownChange:
    pool: BSTCooldownPool | None
    settings: tuple[str, int, int] | None
    summary: str
    token: str


def _preview(topic, pool_id, name, minutes, allowance, *, locked=False):
    def rows(statement):
        if locked:
            statement = statement.with_for_update(read=True).execution_options(populate_existing=True)
        return db.session.scalars(statement).all()

    name = (name or '').strip()
    settings = None
    if name or minutes is not None or allowance is not None:
        if not (0 < len(name) <= 80 and minutes and 1 <= minutes <= MAX_INTERVAL_MINUTES
                and allowance and 1 <= allowance <= 100):
            raise bst.BSTError('Enter a pool name up to 80 characters, an interval of 1–43,200 minutes, and 1–100 listings.')
        settings = name, minutes, allowance
    pool_ids = set(filter(None, (topic.cooldown_pool_id, pool_id)))
    pools = {entry.id: entry for entry in rows(select(BSTCooldownPool).where(
        BSTCooldownPool.group_id == topic.group_id, BSTCooldownPool.id.in_(pool_ids)))}
    old_pool = pools.get(topic.cooldown_pool_id)
    pool = pools.get(pool_id)
    if pool_id and pool is None:
        raise bst.BSTError('Choose a cooldown pool in this group.')
    if settings and any(entry.id != pool_id for entry in rows(select(BSTCooldownPool).filter_by(
            group_id=topic.group_id, name=settings[0]))):
        raise bst.BSTError('Choose a cooldown pool name that is unique in this group.')
    locations = rows(select(BSTTopic).where(
        BSTTopic.group_id == topic.group_id, BSTTopic.cooldown_pool_id.in_(pool_ids)
    ).order_by(BSTTopic.name, BSTTopic.id))
    snapshot = [(entry.id, entry.name, entry.interval_minutes, entry.allowance, entry.rank_benefits)
                for entry in sorted(pools.values(), key=lambda entry: entry.id)]
    token = sha256(json.dumps([topic.id, topic.name, topic.cooldown_pool_id, pool_id or 0, settings, snapshot,
                              [(t.id, t.name, t.cooldown_pool_id) for t in locations]],
                             sort_keys=True).encode()).hexdigest()

    def label(policy):
        return f'{policy[0]}: {policy[2]} listings per {policy[1]} minutes' if policy else 'No cooldown'

    before = (old_pool.name, old_pool.interval_minutes, old_pool.allowance) if old_pool else None
    after = settings or ((pool.name, pool.interval_minutes, pool.allowance) if pool else None)
    lines = [f'{topic.name}\nCurrent: {label(before)}\nProposed: {label(after)}']
    if old_pool and old_pool.id != pool_id:
        remaining = ', '.join(t.name for t in locations if t.cooldown_pool_id == old_pool.id and t.id != topic.id)
        lines.append(f'Locations staying in {old_pool.name}: {remaining or "None"}')
    if after:
        assigned = [t.name for t in locations if pool and t.cooldown_pool_id == pool.id and t.id != topic.id]
        lines.append('Locations under the proposed policy: ' + ', '.join([topic.name, *assigned]))
    lines.append('Existing listings count under the destination policy. The previous pool keeps usage through the move; '
                 'later listings do not count there. Rank benefits and seller overrides may change individual allowances.')
    return CooldownChange(pool, settings, '\n\n'.join(lines), token)


def preview(topic, pool_id, name, minutes, allowance, *, uid=None, web_user=None) -> CooldownChange:
    bst.require_manager(topic, uid, web_user, permission='cooldowns')
    return _preview(topic, pool_id, name, minutes, allowance)


def configure(topic, pool_id, name, minutes, allowance, *, uid=None, web_user=None, expected=None):
    source = bst.require_manager(topic, uid, web_user, permission='cooldowns')
    # Keep reservations on either side of the departure, not across it.
    db.session.execute(update(BSTGroup).where(BSTGroup.id == topic.group_id).values(id=BSTGroup.id))
    db.session.refresh(topic, with_for_update=True)
    change = _preview(topic, pool_id, name, minutes, allowance, locked=True)
    if expected is not None and expected != change.token:
        raise bst.BSTError('Cooldown settings changed since this preview. Review the change again.')
    pool = change.pool
    if change.settings:
        if pool is None:
            pool = BSTCooldownPool(group_id=topic.group_id)
            db.session.add(pool)
        pool.name, pool.interval_minutes, pool.allowance = change.settings
        db.session.flush()
    previous_pool_id = topic.cooldown_pool_id
    topic.cooldown_pool_id = pool.id if pool else None
    if previous_pool_id is not None and previous_pool_id != topic.cooldown_pool_id:
        key = (topic.group_id, topic.id, previous_pool_id)
        departure = db.session.get(BSTCooldownDeparture, key, with_for_update=True)
        now = datetime.utcnow()
        if departure is None:
            db.session.add(BSTCooldownDeparture(group_id=key[0], topic_id=key[1], pool_id=key[2], through_at=now))
        else:
            departure.through_at = now
    bst.event(topic, 'cooldown_configure', uid=uid, web_user=web_user, details={
        'previous_pool_id': previous_pool_id, 'pool_id': topic.cooldown_pool_id,
        'name': pool.name if pool else None, 'minutes': pool.interval_minutes if pool else None,
        'allowance': pool.allowance if pool else None,
    }, source=source)
    db.session.commit()


def configure_rank_benefits(topic, text, *, uid=None, web_user=None):
    source = bst.require_manager(topic, uid, web_user, permission='rank_benefits')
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
              details={'pool_id': pool.id, 'rank_benefits': benefits}, source=source)
    db.session.commit()


def change_seller_allowance(vendor, pool_id, action, reason, allowance, minutes, hours, *, uid=None, web_user=None):
    source = bst.require_manager(vendor.topic, uid, web_user, permission='reset_cooldowns')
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
    }, source=source)
    db.session.commit()
