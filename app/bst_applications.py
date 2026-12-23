"""Group application questions and revision-pinned review."""

import re

from sqlalchemy import and_, func, or_, update

from . import db
from .models import BSTEvent, BSTGroup, BSTVendor


def definition(group):
    from .bst_service import FIELDS
    if group.application_definition:
        return group.application_definition
    return {'questions': [[key, label, True] for key, label in FIELDS.items()],
            'rules': '', 'verify_email': False}


def questions(group):
    return {key: label for key, label, _ in definition(group)['questions']}


def configure(topic, text, rules, verify_email, version, *, uid=None, web_user=None):
    from . import bst_service as bst
    source = bst.require_manager(topic, uid, web_user, permission='applications')
    entries = []
    used = set()
    for line in text.splitlines():
        if not line.strip():
            continue
        parts = [part.strip() for part in line.split('|')]
        if len(parts) != 3:
            raise bst.BSTError('Enter each question as key | required or optional | label.')
        key, requirement, label = parts
        if (not re.fullmatch(r'[a-z][a-z0-9_]{0,19}', key) or key in used
                or key in {'email_verified', 'rules_ack'} or requirement not in {'required', 'optional'}
                or not 1 <= len(label) <= 100):
            raise bst.BSTError('Use unique question keys, a required/optional setting, and labels up to 100 characters.')
        used.add(key)
        entries.append([key, label, requirement == 'required'])
    if not 1 <= len(entries) <= 15 or not any(key == 'vendor_name' and required for key, _, required in entries):
        raise bst.BSTError('Enter up to 15 questions, including a required vendor_name.')
    if verify_email and not any(key == 'email' and required for key, _, required in entries):
        raise bst.BSTError('Email verification requires an email question marked required.')
    rules = (rules or '').strip()
    if len(rules) > 1500:
        raise bst.BSTError('Use at most 1,500 characters for the rules acknowledgment.')
    config = {'questions': entries, 'rules': rules, 'verify_email': bool(verify_email)}
    changed = db.session.execute(update(BSTGroup).where(BSTGroup.id == topic.group_id,
        BSTGroup.application_revision == version).values(application_definition=config,
                                                        application_revision=BSTGroup.application_revision + 1))
    if not changed.rowcount:
        raise bst.BSTError('The group application changed. Reopen the settings.')
    bst.event(topic, 'application_definition', uid=uid, web_user=web_user, source=source,
              details={'revision': version + 1, 'definition': config})
    db.session.commit()


def validate(values, config):
    from . import bst_service as bst
    result = {}
    for key, label, required in config['questions']:
        answer = str(values.get(key) or '').strip()
        if not answer and not required:
            continue
        result[key] = bst.validate_answer(key, answer, {key: label})
    return result


def latest_submission(vendor):
    return BSTEvent.query.filter_by(vendor_id=vendor.id, action='submit').order_by(BSTEvent.id.desc()).first()


def submitted_definition(vendor, event=None):
    event = event or latest_submission(vendor)
    if event and event.details.get('definition'):
        return event.details['definition']
    if vendor.application_revision is None:
        from .bst_service import FIELDS
        return {'questions': [[key, label, True] for key, label in FIELDS.items()],
                'rules': '', 'verify_email': False}
    return definition(vendor.group)


def review(vendor):
    event = latest_submission(vendor) if vendor.status == 'pending' else None
    config = submitted_definition(vendor, event) if vendor.status == 'pending' else definition(vendor.group)
    values = event.details.get('profile', vendor.draft) if event else vendor.draft
    revision = event.details.get('application_revision', vendor.application_revision) if event else vendor.application_revision
    email_verified = bool(values.get('email') and (
        event.details.get('email_verified', vendor.verified_email == values['email']) if event
        else vendor.verified_email == values['email']))
    return {'config': config, 'values': values, 'email_verified': email_verified,
            'rules_acknowledged': bool(config['rules'] and revision is not None and values.get('rules_ack') == revision),
            'fields': answer_rows(config, values, vendor.approved)}


def answer_rows(config, values, approved=None):
    from .bst_service import FIELDS

    approved = approved or {}
    labels = {key: (label, required) for key, label, required in config['questions']}
    for key in dict.fromkeys((*values, *approved)):
        if key not in {'rules_ack', 'email_verified'}:
            labels.setdefault(key, (FIELDS.get(key, key), False))
    rows = [(key, label, required, values.get(key), approved.get(key))
            for key, (label, required) in labels.items()]
    if approved:
        rows.sort(key=lambda row: row[3] == row[4])
    return rows


def pending_order():
    return func.coalesce(BSTVendor.submitted_at, BSTVendor.created_at), BSTVendor.id


def next_pending(vendor, query):
    submitted, row_id = pending_order()
    since = vendor.submitted_at or vendor.created_at
    ordered = query.order_by(submitted, row_id)
    return ordered.filter(or_(submitted > since, and_(submitted == since, row_id > vendor.id))).first() or ordered.first()
