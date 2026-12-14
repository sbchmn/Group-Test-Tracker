"""Private reports and group seller moderation records."""

from datetime import datetime

from sqlalchemy import update
from sqlalchemy.exc import IntegrityError

from . import db
from . import bst_reputation as reputation
from . import bst_service as bst
from .models import BSTSellerReport, BSTSellerStrike


def reason_text(value):
    value = (value or '').strip()
    if not value or len(value) > 1500:
        raise bst.BSTError('Enter a reason of 1 to 1,500 characters.')
    return value


def report(vendor, reporter, description):
    reporter = bst.telegram_id(reporter)
    if reporter == vendor.telegram_user_id or not vendor.approved:
        raise bst.BSTError('This seller cannot be reported from this screen.')
    reputation.require_membership(vendor.group, reporter)
    row = BSTSellerReport(vendor_id=vendor.id, reporter_id=reporter, open_reporter_id=reporter,
                          description=reason_text(description))
    db.session.add(row)
    try:
        db.session.flush()
    except IntegrityError:
        db.session.rollback()
        raise bst.BSTError('You already have an open report for this seller.') from None
    event = bst.event(vendor.topic, 'seller_report', vendor, uid=reporter, details={'report_id': row.id})
    bst.notices(event, vendor, admins=True, text='A private seller report is awaiting review.')
    db.session.commit()


def close_report(vendor, report_id, reason, uid=None, web_user=None):
    bst.require_manager(vendor.topic, uid, web_user)
    reason = reason_text(reason)
    changed = db.session.execute(update(BSTSellerReport).where(
        BSTSellerReport.id == report_id, BSTSellerReport.vendor_id == vendor.id, BSTSellerReport.closed_at.is_(None),
    ).values(open_reporter_id=None, closed_at=datetime.utcnow()))
    if not changed.rowcount:
        raise bst.BSTError('This report is no longer open.')
    bst.event(vendor.topic, 'seller_report_closed', vendor, uid, web_user,
              {'report_id': report_id, 'reason': reason})
    db.session.commit()


def discipline(vendor, kind, reason, uid=None, web_user=None, strike_id=None):
    bst.require_manager(vendor.topic, uid, web_user)
    reason = reason_text(reason)
    if kind in {'warning', 'strike'}:
        row = BSTSellerStrike(vendor_id=vendor.id, kind=kind, reason=reason)
        db.session.add(row)
        db.session.flush()
        strike_id = row.id
    elif kind == 'remove':
        changed = db.session.execute(update(BSTSellerStrike).where(
            BSTSellerStrike.id == strike_id, BSTSellerStrike.vendor_id == vendor.id,
            BSTSellerStrike.removed_at.is_(None),
        ).values(removed_at=datetime.utcnow()))
        if not changed.rowcount:
            raise bst.BSTError('This moderation record is no longer active.')
    else:
        raise bst.BSTError('Choose a warning or strike.')
    item = bst.event(vendor.topic, 'seller_' + kind, vendor, uid, web_user,
                     {'strike_id': strike_id, 'reason': reason})
    text = 'A moderation record was removed.' if kind == 'remove' else f'You received a {kind}. Reason: {reason}'
    bst.notices(item, vendor, text=text)
    db.session.commit()
