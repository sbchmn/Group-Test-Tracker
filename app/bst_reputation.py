"""Group membership checks and audited seller endorsements."""

from dataclasses import dataclass
from datetime import datetime, timedelta, timezone
import re

from sqlalchemy import func, or_, select, update
from sqlalchemy.exc import IntegrityError

from . import db
from . import bst_service as bst
from .models import BSTEvent, BSTGroup, BSTMembershipObservation, BSTTopic, BSTVendor, BSTVouch


DEFAULT_LEVELS = (
    (0, 'New Seller', '🌱', 'New Seller'), (5, 'Growing Seller', '⭐', 'Growing Seller'),
    (15, 'Established Seller', '🔥', 'Established'), (30, 'Respected Seller', '💎', 'Respected Seller'),
    (50, 'Allstar Seller', '🏆', 'Allstar Seller'),
)


def levels(group):
    return group.reputation_levels or DEFAULT_LEVELS


def current_level(vendor, count):
    return next(level for level in reversed(levels(vendor.group)) if count >= level[0])


def reputation(vendor):
    count = BSTVouch.query.filter_by(vendor_id=vendor.id, state='active').count()
    return count, current_level(vendor, count)[1]


def configure(topic, text, sync_tags, *, daily_limit=0, gap_minutes=0, observed_days=None, allow_unknown=None,
              uid=None, web_user=None):
    source = bst.require_manager(topic, uid, web_user, permission='reputation')
    if bool(sync_tags) != topic.group.sync_tags:
        bst.require_manager(topic, uid, web_user, permission='tags')
    entries = []
    for line in text.splitlines():
        if not line.strip():
            continue
        fields = [field.strip() for field in line.split('|')]
        if len(fields) != 4 or not re.fullmatch(r'[0-9]{1,6}', fields[0]):
            raise bst.BSTError('Enter each level as threshold | name | emoji | Telegram tag.')
        threshold, name, emoji, tag = fields
        if not 1 <= len(name) <= 40 or len(emoji) > 8 or not (not tag or re.fullmatch(r'[\w -]{1,16}', tag)):
            raise bst.BSTError('Use a name up to 40 characters and a tag up to 16 letters, digits, spaces, underscores, or hyphens.')
        entries.append([int(threshold), name, emoji, tag])
    thresholds = [entry[0] for entry in entries]
    if not thresholds or thresholds[0] != 0 or thresholds != sorted(set(thresholds)) or len(entries) > 20:
        raise bst.BSTError('Provide up to 20 levels, starting at zero and increasing without duplicates.')
    if not 0 <= daily_limit <= 100 or not 0 <= gap_minutes <= 1440:
        raise bst.BSTError('Set a daily vouch limit of 0–100 and a delay of 0–1,440 minutes.')
    topic.group.reputation_levels = entries
    topic.group.sync_tags = bool(sync_tags)
    topic.group.vouch_daily_limit = daily_limit
    topic.group.vouch_gap_minutes = gap_minutes
    if observed_days is not None:
        if not 0 <= observed_days <= 365:
            raise bst.BSTError('Observed membership must be between 0 and 365 days.')
        topic.group.vouch_observed_days = observed_days
    if allow_unknown is not None:
        topic.group.vouch_allow_unknown = allow_unknown
    from .bst_tags import mark_group
    mark_group(topic.group_id)
    bst.event(topic, 'reputation_configure', uid=uid, web_user=web_user,
              details={'levels': entries, 'sync_tags': bool(sync_tags), 'daily_limit': daily_limit,
                       'gap_minutes': gap_minutes, 'observed_days': topic.group.vouch_observed_days,
                       'allow_unknown': topic.group.vouch_allow_unknown}, source=source)
    db.session.commit()


def configure_marketplace(topic, show_directory, show_leaderboard, *, show_strike_count=False,
                          show_strike_summaries=None, uid=None, web_user=None):
    source, permissions = bst.authorization(uid, topic.chat_id, web_user)
    published_summaries = bool(show_strike_count and (topic.group.show_strike_summaries
                               if show_strike_summaries is None else show_strike_summaries))
    changes = {permission for permission, before, after in (
        ('directory', topic.group.show_directory, show_directory),
        ('leaderboard', topic.group.show_leaderboard, show_leaderboard),
        ('visibility', topic.group.show_strike_count, show_strike_count),
        ('visibility', topic.group.show_strike_summaries, published_summaries),
    ) if before != bool(after)}
    if not permissions.intersection({'directory', 'leaderboard', 'visibility'}) or not changes <= permissions:
        raise bst.BSTError('You do not have permission to change these marketplace settings.')
    topic.group.show_directory = bool(show_directory)
    topic.group.show_leaderboard = bool(show_leaderboard)
    topic.group.show_strike_count = bool(show_strike_count)
    topic.group.show_strike_summaries = published_summaries
    bst.event(topic, 'marketplace_visibility', uid=uid, web_user=web_user,
              details={'directory': bool(show_directory), 'leaderboard': bool(show_leaderboard),
                       'strike_count': bool(show_strike_count), 'strike_summaries': published_summaries}, source=source)
    db.session.commit()


def require_membership(group, uid):
    uid = bst.telegram_id(uid)
    ok, response = bst._telegram_api_post('getChatMember', {'chat_id': group.chat_id, 'user_id': int(uid)})
    member = response.get('result') if ok else None
    user = member.get('user') if isinstance(member, dict) else None
    if not isinstance(user, dict) or str(user.get('id')) != uid or user.get('is_bot') is not False:
        raise bst.BSTError('Unable to verify your Telegram group membership.')
    if member.get('status') not in {'member', 'administrator', 'creator'} and not (
            member.get('status') == 'restricted' and member.get('is_member') is True):
        raise bst.BSTError('Only current group members can use this marketplace.')


def require_vouch_eligibility(vendor, uid):
    if bst.telegram_id(uid) == vendor.telegram_user_id:
        raise bst.BSTError('Sellers cannot vouch for themselves.')
    if not vendor.is_approved or vendor.status == 'revoked' or vendor.suspension_active:
        raise bst.BSTError('This seller is no longer approved in this group.')
    require_membership(vendor.group, uid)
    minimum = vendor.group.vouch_observed_days
    if minimum:
        observation = db.session.get(BSTMembershipObservation, (vendor.group_id, str(uid)))
        if not observation or not observation.active_since:
            if not vendor.group.vouch_allow_unknown:
                raise bst.BSTError('The bot has no observed membership history for you in this group.')
        elif observation.active_since > datetime.utcnow() - timedelta(days=minimum):
            raise bst.BSTError(f'This group requires {minimum} days of observed membership before vouching.')


def observe_member(event):
    chat = event.get('chat') or {}
    member = event.get('new_chat_member') or {}
    user = member.get('user') or {}
    if chat.get('type') not in {'group', 'supergroup'} or user.get('is_bot') or not user.get('id'):
        return
    group = BSTGroup.query.filter_by(chat_id=str(chat.get('id'))).first()
    if not group:
        return
    try:
        received = datetime.fromtimestamp(int(event['date']), timezone.utc).replace(tzinfo=None)
    except (KeyError, TypeError, ValueError, OverflowError, OSError):
        return
    uid = str(user['id'])
    record = db.session.get(BSTMembershipObservation, (group.id, uid))
    if record and received <= record.observed_at:
        return
    active = member.get('status') in {'creator', 'administrator', 'member'} or (
        member.get('status') == 'restricted' and member.get('is_member') is True)
    if record is None:
        record = BSTMembershipObservation(group_id=group.id, telegram_user_id=uid)
        db.session.add(record)
    record.observed_at = received
    record.active_since = (record.active_since or received) if active else None
    try:
        db.session.commit()
    except IntegrityError:
        db.session.rollback()
        record = db.session.get(BSTMembershipObservation, (group.id, uid))
        if record and received > record.observed_at:
            record.observed_at = received
            record.active_since = (record.active_since or received) if active else None
            db.session.commit()


def review_indicators(vendor):
    group_sellers = select(BSTVendor.id).where(BSTVendor.group_id == vendor.group_id)
    issued_to = select(BSTVendor.telegram_user_id).join(BSTVouch, BSTVouch.vendor_id == BSTVendor.id).where(
        BSTVendor.group_id == vendor.group_id, BSTVouch.voucher_id == vendor.telegram_user_id,
        BSTVouch.state == 'active',
    )
    reciprocal = BSTVouch.query.filter(BSTVouch.vendor_id == vendor.id, BSTVouch.state == 'active',
                                       BSTVouch.voucher_id.in_(issued_to)).count()
    recent = BSTEvent.query.filter(BSTEvent.vendor_id == vendor.id, BSTEvent.vendor_id.in_(group_sellers),
                                   BSTEvent.action == 'vouch_add',
                                   BSTEvent.created_at > datetime.utcnow() - timedelta(days=1)).count()
    return reciprocal, recent


def marketplace_sellers(topic, uid, view, page, search='', *, rank_threshold=None, available_here=False):
    require_membership(topic.group, uid)
    if ((view == 'leaderboard' and not topic.group.show_leaderboard)
            or (view in {'directory', 'newest'} and not topic.group.show_directory)
            or view not in {'directory', 'leaderboard', 'newest'} or not topic.enabled):
        raise bst.BSTError('This marketplace view is disabled.')
    counts = db.session.query(BSTVouch.vendor_id, func.count().label('total')).join(
        BSTVendor, BSTVouch.vendor_id == BSTVendor.id).filter(
            BSTVendor.group_id == topic.group_id, BSTVouch.state == 'active').group_by(BSTVouch.vendor_id).subquery()
    count = func.coalesce(counts.c.total, 0)
    name = BSTVendor.approved['vendor_name'].as_string()
    query = db.session.query(BSTVendor, count).outerjoin(counts, counts.c.vendor_id == BSTVendor.id).filter(
        BSTVendor.group_id == topic.group_id, BSTVendor.is_approved.is_(True),
        BSTVendor.status != 'revoked', or_(BSTVendor.suspended.is_(False),
                                         BSTVendor.suspended_until <= datetime.utcnow()),
    )
    if search:
        query = query.filter(func.lower(name).contains(search.lower(), autoescape=True))
    if available_here and bst.options(topic)['verify_email']:
        query = query.filter(BSTVendor.approved['email_verified'].as_boolean().is_(True))
    if rank_threshold is not None:
        thresholds = [level[0] for level in levels(topic.group)]
        if rank_threshold not in thresholds:
            raise bst.BSTError('This rank filter is no longer available.')
        query = query.filter(count >= rank_threshold)
        next_threshold = next((threshold for threshold in thresholds if threshold > rank_threshold), None)
        if next_threshold is not None:
            query = query.filter(count < next_threshold)
    sort = {'directory': func.lower(name), 'leaderboard': count.desc(), 'newest': BSTVendor.created_at.desc()}[view]
    return query.order_by(sort, BSTVendor.id).offset(page * 8).limit(9).all()


@dataclass(frozen=True)
class SellerProfile:
    name: str
    username: str | None
    is_own: bool
    count: int
    level: str
    emoji: str
    approved_at: datetime | None
    description: str
    locations: tuple[str, ...]
    next_level: tuple[str, int] | None
    rank_benefit: tuple[int, int] | None
    strikes: int | None
    summaries: tuple[str, ...]


def marketplace_seller(topic, vendor_id, uid):
    if not topic.enabled or not (topic.group.show_directory or topic.group.show_leaderboard):
        raise bst.BSTError('This group’s public seller profiles are disabled.')
    require_membership(topic.group, uid)
    vendor = bst.group_vendors(topic).filter_by(id=vendor_id).first()
    if not vendor or not vendor.is_approved or vendor.status == 'revoked' or vendor.suspension_active:
        raise bst.BSTError('This seller profile is unavailable.')
    return vendor


def seller_profile(topic, vendor_id, uid) -> SellerProfile:
    from . import bst_cooldowns as cooldowns
    from . import bst_seller_moderation as moderation
    from .models import BSTSellerStrike

    vendor = marketplace_seller(topic, vendor_id, uid)
    count, name = reputation(vendor)
    _, _, emoji, _ = current_level(vendor, count)
    next_rank = next((rank for rank in levels(vendor.group) if rank[0] > count), None)
    locations = BSTTopic.query.filter_by(group_id=vendor.group_id, enabled=True).order_by(BSTTopic.name, BSTTopic.id)
    benefits = cooldowns.posting_eligibility(topic, vendor)
    strike_count = None
    summaries = ()
    if topic.group.show_strike_count:
        strikes = moderation.active_strikes(vendor)
        strike_count = strikes.count()
        if topic.group.show_strike_summaries:
            summaries = tuple(summary for summary, in strikes.with_entities(BSTSellerStrike.public_summary).filter(
                BSTSellerStrike.public_summary.is_not(None)).order_by(BSTSellerStrike.id.desc()).limit(5))
    return SellerProfile(
        name=vendor.approved.get('vendor_name') or 'Seller',
        username=vendor.username, is_own=vendor.telegram_user_id == str(uid),
        count=count, level=name, emoji=emoji, approved_at=vendor.approved_at,
        description=public_description(vendor),
        locations=tuple(location.name for location in locations if bst.eligible(vendor, location)),
        next_level=(next_rank[1], next_rank[0] - count) if next_rank else None,
        rank_benefit=benefits.ranked if not benefits.restriction and benefits.ranked != benefits.standard else None,
        strikes=strike_count, summaries=summaries,
    )


def public_description(vendor):
    entry = BSTEvent.query.filter_by(vendor_id=vendor.id, action='public_profile_description').order_by(
        BSTEvent.id.desc()).first()
    return entry.details.get('description', '') if entry else ''


def set_public_description(vendor, uid, text):
    if vendor.telegram_user_id != str(uid) or not vendor.is_approved or vendor.suspension_active:
        raise bst.BSTError('Your public profile is unavailable.')
    require_membership(vendor.group, uid)
    description = text.strip()
    if len(description) > 500:
        raise bst.BSTError('Use at most 500 characters for your public profile description.')
    value = '' if description.casefold() == 'clear' else description
    if value != public_description(vendor):
        bst.event(vendor.topic, 'public_profile_description', vendor, uid=uid, details={'description': value})
        db.session.commit()


def record_vouch(vendor, voucher_id, action, reason='', uid=None, web_user=None, expected_version=None):
    voucher_id = bst.telegram_id(voucher_id)
    source = None
    if action == 'add':
        if str(uid) != voucher_id:
            raise bst.BSTError('You can only confirm your own vouch.')
        require_vouch_eligibility(vendor, voucher_id)
        check_vouch_rate(vendor.group, voucher_id)
    elif action == 'withdraw':
        if str(uid) != voucher_id:
            raise bst.BSTError('You can only withdraw your own vouch.')
    elif action == 'invalidate':
        source = bst.require_manager(vendor.topic, uid, web_user, permission='vouches')
        reason = reason.strip()
        if not reason or len(reason) > 2000:
            raise bst.BSTError('Enter an invalidation reason of up to 2000 characters.')
    else:
        raise bst.BSTError('Unknown vouch action.')

    row = db.session.get(BSTVouch, (vendor.id, voucher_id))
    if action == 'add' and row is None:
        if expected_version != 0:
            raise bst.BSTError('This vouch confirmation expired.')
        db.session.add(BSTVouch(vendor_id=vendor.id, voucher_id=voucher_id, state='active'))
        try:
            db.session.flush()
        except IntegrityError:
            db.session.rollback()
            raise bst.BSTError('This vouch changed. Reopen the seller profile.') from None
    else:
        previous = 'withdrawn' if action == 'add' else 'active'
        state = {'add': 'active', 'withdraw': 'withdrawn', 'invalidate': 'invalidated'}[action]
        if row is None or row.state != previous or row.version != expected_version:
            raise bst.BSTError('This vouch cannot be changed from this screen.')
        changed = db.session.execute(update(BSTVouch).where(
            BSTVouch.vendor_id == vendor.id, BSTVouch.voucher_id == voucher_id,
            BSTVouch.version == expected_version, BSTVouch.state == previous,
        ).values(state=state, version=BSTVouch.version + 1))
        if not changed.rowcount:
            raise bst.BSTError('This vouch changed. Reopen the seller profile.')
    bst.event(vendor.topic, f'vouch_{action}', vendor, uid=uid, web_user=web_user,
              details={'voucher_id': voucher_id, 'reason': reason}, source=source)
    if vendor.group.sync_tags:
        from .bst_tags import schedule
        schedule(vendor)
    db.session.commit()


def check_vouch_rate(group, uid):
    if not (group.vouch_daily_limit or group.vouch_gap_minutes):
        return
    # A lock by group serializes the optional limits across different sellers.
    db.session.execute(update(BSTGroup).where(BSTGroup.id == group.id).values(chat_id=BSTGroup.chat_id))
    db.session.refresh(group)
    now = datetime.utcnow()
    recent = db.session.execute(select(BSTEvent.created_at).join(BSTTopic, BSTTopic.id == BSTEvent.topic_id).where(
        BSTTopic.group_id == group.id, BSTEvent.actor_telegram_id == uid, BSTEvent.action == 'vouch_add',
        BSTEvent.created_at > now - timedelta(days=1),
    ).order_by(BSTEvent.created_at.desc()).limit(max(1, group.vouch_daily_limit)).with_for_update(read=True)).scalars().all()
    if group.vouch_daily_limit and len(recent) >= group.vouch_daily_limit:
        raise bst.BSTError('You have reached this group’s vouch limit for the last 24 hours.')
    if recent and recent[0] > now - timedelta(minutes=group.vouch_gap_minutes):
        raise bst.BSTError('Wait before issuing another vouch in this group.')
