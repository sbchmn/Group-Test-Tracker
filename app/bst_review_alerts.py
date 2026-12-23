"""Group-scoped preferences and durable delivery of application alerts."""

from datetime import datetime, timedelta, timezone
import re

from sqlalchemy import update
from sqlalchemy.exc import IntegrityError

from . import db
from . import bst_applications as applications
from .models import BSTEvent, BSTGroupDelegate, BSTNotice, BSTReviewPreference, BSTTopic, BSTVendor, User
from .service_urls import public_url
from .telegram_client import DeliveryOutcome


def preference(topic, uid, *, mode=None, reminder_hours=None):
    from . import bst_service as bst

    bst.require_manager(topic, uid)
    if mode is not None and mode not in {'immediate', 'digest', 'off'}:
        raise bst.BSTError('Select a supported review alert preference.')
    if reminder_hours is not None and reminder_hours not in {0, 24, 72}:
        raise bst.BSTError('Select one of the available reminder intervals.')
    key = topic.group_id, str(uid)
    row = db.session.get(BSTReviewPreference, key)
    if mode is None and reminder_hours is None:
        return row
    if row is None:
        try:
            with db.session.begin_nested():
                row = BSTReviewPreference(group_id=key[0], telegram_user_id=key[1])
                db.session.add(row)
        except IntegrityError:
            row = db.session.get(BSTReviewPreference, key)
    if mode is not None:
        if row.mode != mode:
            row.digest_since = row.digest_due_at = None
        row.mode = mode
    if reminder_hours is not None:
        row.reminder_hours = reminder_hours
    db.session.commit()
    return row


def review_link(prefix, record_id):
    from . import bst_service as bst

    username = str(bst._get_config('telegram_bot_username') or '').strip().lstrip('@')
    if re.fullmatch(r'[A-Za-z0-9_]+', username):
        return f'https://t.me/{username}?start={prefix}_{record_id}'
    return ''


def _destination(uid, account):
    return f'gtm:{account.id}' if account else f'tga:{uid}'


def _application_body(item, topic, account, *, reminder=False):
    title = 'A B/S/T application is still awaiting review.' if reminder else 'A B/S/T application is ready for review.'
    link = review_link('bsrview', item.vendor_id)
    body = f'{title}\nTopic: {topic.name}'
    if link:
        body += f'\nReview application: {link}'
    else:
        body += '\nOpen /bstadmin in Telegram.'
    if account and account.is_admin and (web_url := item.details.get('review_web_url')):
        body += f'\nReview in GTM: {web_url}'
    return body


def _schedule(item, topic, uid, account, pref):
    destination = _destination(uid, account)
    mode = pref.mode if pref else 'immediate'
    if mode == 'off':
        return
    if mode == 'digest':
        now = datetime.utcnow()
        db.session.execute(update(BSTReviewPreference).where(
            BSTReviewPreference.group_id == topic.group_id, BSTReviewPreference.telegram_user_id == uid,
            BSTReviewPreference.mode == 'digest', BSTReviewPreference.digest_due_at.is_(None),
        ).values(digest_since=item.created_at, digest_due_at=now + timedelta(hours=1)))
    elif not BSTNotice.query.filter_by(event_id=item.id, recipient=destination).first():
        db.session.add(BSTNotice(event_id=item.id, recipient=destination, subject='B/S/T application to review',
                                 body=_application_body(item, topic, account)))
    if pref and pref.reminder_hours:
        recipient = f'reminder:{destination}'
        if not BSTNotice.query.filter_by(event_id=item.id, recipient=recipient).first():
            db.session.add(BSTNotice(event_id=item.id, recipient=recipient, subject='B/S/T review reminder',
                                     body=_application_body(item, topic, account, reminder=True),
                                     next_attempt_at=item.created_at + timedelta(hours=pref.reminder_hours)))


def prepare_submission(item, vendor):
    from . import bst_service as bst

    item.details = dict(item.details, review_discovery_at=0, notice_permission='view_applications',
                        review_web_url=public_url('bst.vendor_detail', vendor_id=vendor.id))
    prefs = {row.telegram_user_id: row for row in BSTReviewPreference.query.filter_by(group_id=vendor.group_id)}
    delegates = {row.telegram_user_id for row in BSTGroupDelegate.query.filter_by(group_id=vendor.group_id)
                 if 'view_applications' in bst.expand_permissions(row.permissions)}
    actor_ids = delegates | prefs.keys()
    accounts = {user.telegram_user_id: user for user in User.query.filter(
        User.is_active.is_(True), User.telegram_user_id.isnot(None),
        db.or_(User.is_admin.is_(True), User.telegram_user_id.in_(actor_ids)),
    )}
    for uid in sorted(actor_ids | accounts.keys()):
        _schedule(item, vendor.topic, uid, accounts.get(uid), prefs.get(uid))


def discover_linked_native_reviewers(now):
    """Preserve alerts for linked native admins whose roles need a Telegram lookup."""
    from . import bst_service as bst

    due = int(now.replace(tzinfo=timezone.utc).timestamp())
    candidates = BSTEvent.query.filter(BSTEvent.action == 'submit', BSTEvent.created_at > now - timedelta(days=1),
        BSTEvent.details['review_discovery_at'].as_integer() <= due).order_by(BSTEvent.id).limit(20).all()
    if not candidates:
        return
    groups = {}
    for candidate in candidates:
        topic = db.session.get(BSTTopic, candidate.topic_id)
        if not topic:
            continue
        if topic.group_id not in groups:
            ok, response = bst._telegram_api_post('getChatAdministrators', {'chat_id': topic.chat_id})
            groups[topic.group_id] = DeliveryOutcome.from_response(ok, response), response.get('result')
        outcome, members = groups[topic.group_id]
        item = BSTEvent.query.filter_by(id=candidate.id).with_for_update().populate_existing().one()
        discovery = item.details.get('review_discovery_at')
        if discovery is None or discovery > due:
            db.session.rollback()
            continue
        details = dict(item.details)
        if outcome.deferred or outcome.uncertain:
            details['review_discovery_at'] = due + max(60, outcome.retry_after or 0)
        else:
            details.pop('review_discovery_at', None)
        item.details = details
        if outcome.delivered and isinstance(members, list):
            ids = {str(member['user']['id']) for member in members if isinstance(member, dict)
                   and isinstance(member.get('user'), dict) and member['user'].get('id') and not member['user'].get('is_bot')}
            for account in User.query.filter(User.is_active.is_(True), User.is_admin.is_(False), User.telegram_user_id.in_(ids)):
                pref = db.session.get(BSTReviewPreference, (topic.group_id, account.telegram_user_id))
                _schedule(item, topic, account.telegram_user_id, account, pref)
        db.session.commit()


def prepare_due_digests(now):
    from . import bst_service as bst

    due = db.session.execute(db.select(BSTReviewPreference.group_id, BSTReviewPreference.telegram_user_id,
                                       BSTReviewPreference.digest_due_at, BSTReviewPreference.digest_since)
                             .where(BSTReviewPreference.mode == 'digest', BSTReviewPreference.digest_due_at <= now)
                             .order_by(BSTReviewPreference.digest_due_at).limit(20)).all()
    for group_id, uid, due_at, since in due:
        claimed = db.session.execute(update(BSTReviewPreference).where(
            BSTReviewPreference.group_id == group_id, BSTReviewPreference.telegram_user_id == uid,
            BSTReviewPreference.mode == 'digest', BSTReviewPreference.digest_due_at == due_at,
        ).values(digest_due_at=None, digest_since=None))
        if not claimed.rowcount:
            db.session.rollback()
            continue
        submissions = db.select(BSTEvent.vendor_id).where(BSTEvent.action == 'submit', BSTEvent.created_at >= since)
        pending = BSTVendor.query.filter(BSTVendor.group_id == group_id, BSTVendor.status == 'pending',
                                         BSTVendor.id.in_(submissions))
        first = pending.order_by(BSTVendor.submitted_at, BSTVendor.id).first()
        if first:
            account = User.query.filter_by(telegram_user_id=uid, is_active=True).first()
            item = bst.event(first.topic, 'review_digest', details={'notice_permission': 'view_applications'})
            body = f'{pending.count()} B/S/T applications are awaiting review.\nTopic: {first.topic.name}'
            if link := review_link('bsrqueue', first.topic_id):
                body += f'\nOpen pending applications: {link}'
            else:
                body += '\nOpen /bstadmin in Telegram.'
            db.session.add(BSTNotice(event_id=item.id, recipient=_destination(uid, account),
                                     subject='B/S/T review digest', body=body))
        db.session.commit()


def notice_allowed(item, topic, uid, reminder, now):
    if item.action not in {'submit', 'review_digest'}:
        return True
    pref = db.session.get(BSTReviewPreference, (topic.group_id, uid))
    mode = pref.mode if pref else 'immediate'
    if item.action == 'review_digest':
        return mode == 'digest' and BSTVendor.query.filter_by(group_id=topic.group_id, status='pending').first() is not None
    vendor = db.session.get(BSTVendor, item.vendor_id)
    latest = applications.latest_submission(vendor) if vendor and vendor.status == 'pending' else None
    pending = latest and latest.id == item.id
    if not pending or mode == 'off':
        return False
    if reminder:
        return bool(pref and pref.reminder_hours and now >= item.created_at + timedelta(hours=pref.reminder_hours))
    return mode == 'immediate'
