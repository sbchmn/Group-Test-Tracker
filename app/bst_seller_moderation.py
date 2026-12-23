"""Private reports and group seller moderation records."""

from datetime import datetime, timedelta

from sqlalchemy import or_, update
from sqlalchemy.exc import IntegrityError

from . import db
from . import bst_reputation as reputation
from . import bst_service as bst
from .models import BSTEvent, BSTSellerReport, BSTSellerStrike, BSTTopic, BSTVendor


REPORT_CATEGORIES = {'transaction', 'listing', 'conduct', 'fraud', 'other'}
RESOLUTIONS = {'no_action', 'resolved', 'moderation', 'duplicate'}
STRIKE_CATEGORIES = {'listing', 'transaction', 'conduct', 'safety', 'other'}


def reason_text(value):
    value = (value or '').strip()
    if not value or len(value) > 1500:
        raise bst.BSTError('Enter a reason of 1 to 1,500 characters.')
    return value


def report(vendor, reporter, description, *, category='other', evidence=None):
    reporter = bst.telegram_id(reporter)
    if reporter == vendor.telegram_user_id or not vendor.approved:
        raise bst.BSTError('This seller cannot be reported from this screen.')
    reputation.require_membership(vendor.group, reporter)
    if category not in REPORT_CATEGORIES:
        raise bst.BSTError('Select a report category.')
    row = BSTSellerReport(vendor_id=vendor.id, reporter_id=reporter, open_reporter_id=reporter,
                          description=reason_text(description), category=category,
                          evidence=reason_text(evidence) if evidence else None)
    db.session.add(row)
    try:
        db.session.flush()
    except IntegrityError:
        db.session.rollback()
        raise bst.BSTError('You already have an open report for this seller.') from None
    event = bst.event(vendor.topic, 'seller_report', vendor, uid=reporter, details={'report_id': row.id})
    bst.notices(event, vendor, admins=True, text='A private seller report is awaiting review.', permission='reports')
    db.session.commit()


def close_report(vendor, report_id, reason, uid=None, web_user=None, resolution='resolved', strike_id=None):
    source = bst.require_manager(vendor.topic, uid, web_user, permission='reports')
    reason = reason_text(reason)
    if resolution not in RESOLUTIONS:
        raise bst.BSTError('Select a report resolution.')
    if strike_id is not None and not BSTSellerStrike.query.filter_by(id=strike_id, vendor_id=vendor.id).first():
        raise bst.BSTError('Choose a moderation record for this seller.')
    changed = db.session.execute(update(BSTSellerReport).where(
        BSTSellerReport.id == report_id, BSTSellerReport.vendor_id == vendor.id, BSTSellerReport.closed_at.is_(None),
    ).values(open_reporter_id=None, closed_at=datetime.utcnow(), state='resolved', resolution=resolution))
    if not changed.rowcount:
        raise bst.BSTError('This report is no longer open.')
    bst.event(vendor.topic, 'seller_report_closed', vendor, uid, web_user,
              {'report_id': report_id, 'reason': reason, 'resolution': resolution, 'strike_id': strike_id}, source=source)
    db.session.commit()


def request_information(vendor, report_id, question, uid=None, web_user=None):
    source = bst.require_manager(vendor.topic, uid, web_user, permission='reports')
    row = BSTSellerReport.query.filter_by(id=report_id, vendor_id=vendor.id, closed_at=None).with_for_update().first()
    if not row:
        raise bst.BSTError('This report is no longer open.')
    row.state = 'waiting_for_member'
    row.information_request = reason_text(question)
    row.information_response = None
    item = bst.event(vendor.topic, 'report_information_requested', vendor, uid, web_user,
                     {'report_id': row.id}, source=source)
    from .models import BSTNotice
    db.session.add(BSTNotice(event_id=item.id, recipient=f'tg:{row.reporter_id}', subject='Private B/S/T report',
                             body='A reviewer asked for more information. Open /reports privately in the bot.'))
    db.session.commit()


def submit_information(row, uid, reply):
    vendor = db.session.get(BSTVendor, row.vendor_id)
    if row.reporter_id != str(uid) or row.state != 'waiting_for_member' or not vendor:
        raise bst.BSTError('This report is not waiting for your response.')
    reputation.require_membership(vendor.group, uid)
    result = db.session.execute(update(BSTSellerReport).where(BSTSellerReport.id == row.id,
        BSTSellerReport.reporter_id == str(uid), BSTSellerReport.state == 'waiting_for_member',
    ).values(state='reviewing', information_response=reason_text(reply)))
    if not result.rowcount:
        raise bst.BSTError('This request is no longer active.')
    item = bst.event(vendor.topic, 'report_information_received', vendor, uid=uid, details={'report_id': row.id})
    bst.notices(item, vendor, admins=True, text='A private report has a new response.', permission='reports')
    db.session.commit()


def configure_strikes(topic, expiry_days, threshold, suspension_hours, *, uid=None, web_user=None):
    source = bst.require_manager(topic, uid, web_user, permission='strike')
    if not 0 <= expiry_days <= 365 or not 0 <= threshold <= 25 or not 0 <= suspension_hours <= 8760:
        raise bst.BSTError('Use 0–365 expiry days, 0–25 strikes, and 0–8,760 suspension hours.')
    if threshold and not suspension_hours:
        raise bst.BSTError('Enter a temporary suspension duration for automatic escalation.')
    topic.group.strike_policy = {'expiry_days': expiry_days, 'threshold': threshold, 'suspension_hours': suspension_hours}
    bst.event(topic, 'strike_policy', uid=uid, web_user=web_user, details=topic.group.strike_policy, source=source)
    db.session.commit()


def active_strikes(vendor):
    return BSTSellerStrike.query.filter(
        BSTSellerStrike.vendor_id == vendor.id, BSTSellerStrike.kind == 'strike',
        BSTSellerStrike.removed_at.is_(None),
        or_(BSTSellerStrike.expires_at.is_(None), BSTSellerStrike.expires_at > datetime.utcnow()),
    )


def discipline(vendor, kind, reason, uid=None, web_user=None, strike_id=None, *,
               category='other', severity='standard', expiry_days=None, topic_id=None, message_id=None, evidence=None,
               public_summary=None, commit=True):
    permission = {'warning': 'warning', 'strike': 'strike', 'remove': 'reverse_strike'}.get(kind)
    if permission is None:
        raise bst.BSTError('Choose a warning or strike.')
    source = bst.require_manager(vendor.topic, uid, web_user, permission=permission)
    reason = reason_text(reason)
    public_summary = (public_summary or '').strip()
    if public_summary:
        bst.require_manager(vendor.topic, uid, web_user, permission='visibility')
        if kind != 'strike' or len(public_summary) > 300:
            raise bst.BSTError('A public strike summary can contain at most 300 characters.')
    policy = vendor.group.strike_policy or {}
    suspension_id = None
    if kind in {'warning', 'strike'}:
        if category not in STRIKE_CATEGORIES or severity not in {'minor', 'standard', 'serious'}:
            raise bst.BSTError('Choose a valid category and severity.')
        if topic_id is not None and not BSTTopic.query.filter_by(id=topic_id, group_id=vendor.group_id).first():
            raise bst.BSTError('Choose a selling location in this group.')
        if message_id is not None and (topic_id is None or not str(message_id).isascii()
                                       or not str(message_id).isdigit() or len(str(message_id)) > 20):
            raise bst.BSTError('Provide a numeric message ID and its selling location.')
        if expiry_days is None:
            expiry_days = policy.get('expiry_days', 0)
        if not 0 <= expiry_days <= 365:
            raise bst.BSTError('Enter 0 for no expiration or up to 365 days.')
        db.session.execute(update(BSTVendor).where(BSTVendor.id == vendor.id).values(version=BSTVendor.version))
        row = BSTSellerStrike(vendor_id=vendor.id, kind=kind, reason=reason, category=category, severity=severity,
                              expires_at=datetime.utcnow() + timedelta(days=expiry_days) if expiry_days else None,
                              moderator_telegram_id=str(uid) if uid else None, moderator_gtm_id=web_user.id if web_user else None,
                              related_topic_id=topic_id, related_message_id=str(message_id) if message_id else None,
                              evidence=reason_text(evidence) if evidence else None, public_summary=public_summary or None)
        db.session.add(row)
        db.session.flush()
        strike_id = row.id
        if kind == 'strike' and policy.get('threshold') and active_strikes(vendor).count() == policy['threshold']:
            suspension_id = bst.add_suspension(vendor, 'Configured strike escalation.',
                                               datetime.utcnow() + timedelta(hours=policy['suspension_hours']))
            from .bst_tags import schedule
            schedule(vendor)
    elif kind == 'remove':
        changed = db.session.execute(update(BSTSellerStrike).where(
            BSTSellerStrike.id == strike_id, BSTSellerStrike.vendor_id == vendor.id,
            BSTSellerStrike.removed_at.is_(None),
        ).values(removed_at=datetime.utcnow()))
        if not changed.rowcount:
            raise bst.BSTError('This moderation record is no longer active.')
    item = bst.event(vendor.topic, 'seller_' + kind, vendor, uid, web_user,
                     {'strike_id': strike_id, 'reason': reason, 'suspension_id': suspension_id}, source=source)
    text = 'A moderation record was removed.' if kind == 'remove' else f'You received a {kind}. Reason: {reason}'
    if suspension_id:
        text += ' The configured strike threshold also triggered a temporary suspension.'
    bst.notices(item, vendor, text=text)
    if commit:
        db.session.commit()


def appeal(vendor, strike_id, uid, reason):
    if vendor.telegram_user_id != str(uid):
        raise bst.BSTError('You can only appeal your own strike.')
    reputation.require_membership(vendor.group, uid)
    reason = reason_text(reason)
    db.session.execute(update(BSTVendor).where(BSTVendor.id == vendor.id).values(version=BSTVendor.version))
    if not active_strikes(vendor).filter(BSTSellerStrike.id == strike_id).first():
        raise bst.BSTError('This strike is no longer active.')
    if BSTEvent.query.filter(BSTEvent.vendor_id == vendor.id, BSTEvent.action == 'strike_appeal',
                             BSTEvent.details['strike_id'].as_integer() == strike_id).first():
        raise bst.BSTError('You already appealed this strike.')
    item = bst.event(vendor.topic, 'strike_appeal', vendor, uid=uid, details={'strike_id': strike_id, 'reason': reason})
    bst.notices(item, vendor, admins=True, text='A strike appeal is awaiting review.', permission='reverse_strike')
    db.session.commit()


def resolve_appeal(vendor, appeal_id, accept, reason, *, uid=None, web_user=None):
    source = bst.require_manager(vendor.topic, uid, web_user, permission='reverse_strike')
    reason = reason_text(reason)
    db.session.execute(update(BSTVendor).where(BSTVendor.id == vendor.id).values(version=BSTVendor.version))
    item = BSTEvent.query.filter_by(id=appeal_id, vendor_id=vendor.id, action='strike_appeal').first()
    if not item or BSTEvent.query.filter(BSTEvent.vendor_id == vendor.id, BSTEvent.action == 'strike_appeal_resolved',
                                        BSTEvent.details['appeal_id'].as_integer() == appeal_id).first():
        raise bst.BSTError('This appeal is no longer pending.')
    if accept:
        discipline(vendor, 'remove', reason, uid, web_user, strike_id=item.details['strike_id'], commit=False)
    record = bst.event(vendor.topic, 'strike_appeal_resolved', vendor, uid, web_user,
                       {'appeal_id': appeal_id, 'accepted': accept, 'reason': reason}, source=source)
    bst.notices(record, vendor, text=f'Your strike appeal was {"accepted" if accept else "declined"}. Reason: {reason}')
    db.session.commit()


def pending_appeals(group_id):
    from sqlalchemy.orm import aliased

    resolution = aliased(BSTEvent)
    resolved = db.select(resolution.id).where(
        resolution.vendor_id == BSTEvent.vendor_id, resolution.action == 'strike_appeal_resolved',
        resolution.details['appeal_id'].as_integer() == BSTEvent.id,
    ).exists()
    return BSTEvent.query.join(BSTVendor, BSTVendor.id == BSTEvent.vendor_id).filter(
        BSTVendor.group_id == group_id, BSTEvent.action == 'strike_appeal', ~resolved)
