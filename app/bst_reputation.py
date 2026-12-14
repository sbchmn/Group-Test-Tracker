"""Group membership checks and audited seller endorsements."""

from datetime import datetime, timedelta
import re

from sqlalchemy import and_, func, or_, select, update
from sqlalchemy.exc import IntegrityError

from . import db
from . import bst_service as bst
from .models import BSTEvent, BSTGroup, BSTTopic, BSTVendor, BSTVouch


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


def configure(topic, text, sync_tags, *, daily_limit=0, gap_minutes=0, uid=None, web_user=None):
    bst.require_manager(topic, uid, web_user, permission='topics')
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
    db.session.execute(update(BSTVendor).where(
        BSTVendor.group_id == topic.group_id,
        or_(BSTVendor.tag_applied.is_not(None), and_(bool(sync_tags), BSTVendor.is_approved.is_(True)),
            and_(bool(sync_tags), BSTVendor.suspended.is_(True))),
    ).values(tag_due_at=datetime.utcnow()))
    bst.event(topic, 'reputation_configure', uid=uid, web_user=web_user,
              details={'levels': entries, 'sync_tags': bool(sync_tags), 'daily_limit': daily_limit,
                       'gap_minutes': gap_minutes})
    db.session.commit()


def configure_marketplace(topic, show_directory, show_leaderboard, *, show_strike_count=False, uid=None, web_user=None):
    bst.require_manager(topic, uid, web_user, permission='topics')
    topic.group.show_directory = bool(show_directory)
    topic.group.show_leaderboard = bool(show_leaderboard)
    topic.group.show_strike_count = bool(show_strike_count)
    bst.event(topic, 'marketplace_visibility', uid=uid, web_user=web_user,
              details={'directory': bool(show_directory), 'leaderboard': bool(show_leaderboard),
                       'strike_count': bool(show_strike_count)})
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


def marketplace_sellers(topic, uid, view, page, search=''):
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
    sort = {'directory': func.lower(name), 'leaderboard': count.desc(), 'newest': BSTVendor.created_at.desc()}[view]
    return query.order_by(sort, BSTVendor.id).offset(page * 8).limit(9).all()


def record_vouch(vendor, voucher_id, action, reason='', uid=None, web_user=None, expected_version=None):
    voucher_id = bst.telegram_id(voucher_id)
    if action == 'add':
        if str(uid) != voucher_id:
            raise bst.BSTError('You can only confirm your own vouch.')
        require_vouch_eligibility(vendor, voucher_id)
        check_vouch_rate(vendor.group, voucher_id)
    elif action == 'withdraw':
        if str(uid) != voucher_id:
            raise bst.BSTError('You can only withdraw your own vouch.')
    elif action == 'invalidate':
        bst.require_manager(vendor.topic, uid, web_user)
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
              details={'voucher_id': voucher_id, 'reason': reason})
    if vendor.group.sync_tags:
        vendor.tag_due_at = datetime.utcnow()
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
