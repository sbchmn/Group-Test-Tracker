"""BST identity, permissions, application transitions, and delivery.

Telegram vendors and group administrators do not need GTM accounts. All web and
bot actions share these transitions, including optimistic revision checks.
"""
import hashlib
import html
import secrets
from datetime import datetime, timedelta
from types import SimpleNamespace

from email_validator import validate_email, EmailNotValidError
from flask import current_app
from sqlalchemy import or_, update
from sqlalchemy.exc import IntegrityError

from . import db
from . import bst_applications as applications
from .models import BSTGroup, BSTGroupDelegate, BSTSuspension, BSTTopic, BSTVendor, BSTEvent, BSTNotice, BSTConversation, User
from .notifications import (
    _telegram_api_post, _get_config, append_notification_log,
    send_notification_message, send_mailjet_message, telegram_private_destination,
)
from .service_urls import public_url
from .telegram_client import DeliveryOutcome

FIELDS = {
    'vendor_name': 'Vendor name', 'email': 'Email', 'guarantees': 'Vendor guarantees',
    'dispute_contact': 'Dispute resolution contact', 'dispute_process': 'Dispute resolution process',
}
OPTIONS = {
    'allow_text': ('Allow text-only listings', True),
    'allow_photos': ('Allow photos', True),
    'allow_documents': ('Allow image files', False),
    'allow_captions': ('Allow captions', True),
    'allow_albums': ('Allow photo albums', True),
    'allow_links': ('Allow links', False),
    'require_image': ('Require an image', False),
    'require_caption': ('Require captions on images', False),
    'allow_forwards': ('Allow forwarded listings', False),
    'verify_email': ('Require verified vendor email', False),
    'exempt_replies': ('Allow ordinary replies without seller approval', False),
    'image_listings_only': ('Treat only photo, document, and album posts as listings', False),
    'exempt_native_admins': ('Exempt identifiable Telegram owners and administrators', False),
}
DELEGATED_PERMISSIONS = {
    'view_applications': 'View seller applications',
    'review_applications': 'Review applications and request changes',
    'approve': 'Approve applicants',
    'deny': 'Deny applications',
    'preapprove': 'Preapprove sellers',
    'suspend': 'Suspend sellers',
    'reinstate': 'Lift suspensions',
    'revoke': 'Revoke or restore approvals',
    'warning': 'Issue warnings',
    'strike': 'Issue strikes',
    'reverse_strike': 'Reverse strikes',
    'reports': 'Review private reports',
    'vouches': 'Moderate vouches',
    'manage_topics': 'Manage selling locations',
    'listing_rules': 'Manage listing rules',
    'applications': 'Configure applications',
    'cooldowns': 'Manage cooldown pools',
    'reset_cooldowns': 'Adjust seller posting allowances',
    'reputation': 'Configure reputation',
    'rank_benefits': 'Configure rank benefits',
    'tags': 'Manage member tags',
    'directory': 'Configure the seller directory',
    'leaderboard': 'Configure leaderboards',
    'visibility': 'Configure public moderation visibility',
    'audit': 'Read audit history',
    'delegate': 'Delegate permissions',
}
LEGACY_PERMISSIONS = {
    'topics': {'manage_topics', 'listing_rules', 'applications', 'cooldowns', 'reputation',
               'rank_benefits', 'tags', 'directory', 'leaderboard', 'visibility'},
    'sellers': {'view_applications', 'review_applications', 'approve', 'deny', 'preapprove',
                'suspend', 'reinstate', 'revoke', 'warning', 'strike', 'reverse_strike',
                'reports', 'vouches', 'reset_cooldowns', 'audit'},
}
ROLES = {
    'administrator': set(DELEGATED_PERMISSIONS),
    'reviewer': {'view_applications', 'review_applications', 'approve', 'deny'},
    'moderator': {'view_applications', 'suspend', 'reinstate', 'revoke', 'warning', 'strike',
                  'reverse_strike', 'reports', 'reset_cooldowns'},
    'reputation_moderator': {'vouches', 'view_applications'},
    'auditor': {'view_applications', 'audit'},
}
DECISION_PERMISSIONS = {'approve': 'approve', 'deny': 'deny', 'changes': 'review_applications',
                        'suspend': 'suspend', 'reinstate': 'reinstate', 'revoke': 'revoke', 'restore': 'revoke'}


class BSTError(ValueError):
    pass


def options(topic):
    return {key: bool((topic.options or {}).get(key, default)) for key, (_, default) in OPTIONS.items()}


def validate_options(values):
    values = {key: bool(values.get(key, default)) for key, (_, default) in OPTIONS.items()}
    images = values['allow_photos'] or values['allow_documents']
    if values['require_image'] and not images:
        raise BSTError('Requiring an image needs photos or image files enabled.')
    if values['require_caption'] and (not images or not values['allow_captions']):
        raise BSTError('Requiring captions needs an image format and captions enabled.')
    if values['allow_albums'] and not values['allow_photos']:
        raise BSTError('Photo albums need photos enabled.')
    if not values['allow_text'] and not images:
        raise BSTError('Allow at least one listing format.')
    return values


def telegram_id(value):
    raw = str(value or '').strip()
    if not raw.isdigit() or int(raw) <= 0 or len(raw) > 20:
        raise BSTError('Enter a positive numeric Telegram user ID, not a username.')
    return str(int(raw))


def validate_answer(field, value, fields=None):
    fields = FIELDS if fields is None else fields
    value = str(value or '').strip()
    limit = 160 if field == 'vendor_name' else 254 if field == 'email' else 3000
    if field not in fields or not value or len(value) > limit:
        raise BSTError(f'{fields.get(field, "Answer")} is required (maximum {limit} characters).')
    if field == 'email':
        try:
            value = validate_email(value, check_deliverability=False).normalized
        except EmailNotValidError:
            raise BSTError('Enter a valid email address.') from None
    return value


def profile(values):
    return {field: validate_answer(field, values.get(field)) for field in FIELDS}


def linked_admin(uid):
    return User.query.filter_by(telegram_user_id=str(uid), is_admin=True, is_active=True).first()


def expand_permissions(entries):
    permissions = set()
    for entry in entries:
        permissions.update(LEGACY_PERMISSIONS.get(entry, ROLES.get(entry, {entry})))
    return permissions


def authorization(uid, chat_id, web_user=None):
    full = set(DELEGATED_PERMISSIONS)
    if web_user is not None and web_user.is_authenticated and web_user.is_active and web_user.is_admin:
        return 'gtm_web', full
    if not uid:
        return None, set()
    if linked_admin(uid):
        return 'gtm_linked', full
    ok, response = _telegram_api_post('getChatMember', {'chat_id': str(chat_id), 'user_id': int(uid)})
    member = response.get('result') if ok else None
    if not isinstance(member, dict) or (member.get('user') or {}).get('is_bot'):
        return None, set()
    if member.get('user') and str(member['user'].get('id')) != str(uid):
        return None, set()
    if member.get('status') in {'creator', 'administrator'}:
        return ('telegram_owner' if member['status'] == 'creator' else 'telegram_admin'), full
    if member.get('status') != 'member' and not (member.get('status') == 'restricted' and member.get('is_member') is True):
        return None, set()
    grant = BSTGroupDelegate.query.join(BSTGroup).filter(
        BSTGroup.chat_id == str(chat_id), BSTGroupDelegate.telegram_user_id == str(uid)).first()
    return ('delegated', expand_permissions(grant.permissions) & DELEGATED_PERMISSIONS.keys()) if grant else (None, set())


def is_native_admin(uid, chat_id):
    ok, response = _telegram_api_post('getChatMember', {'chat_id': str(chat_id), 'user_id': int(uid)})
    member = response.get('result') if ok else None
    user = member.get('user') if isinstance(member, dict) else None
    return bool(user and str(user.get('id')) == str(uid) and user.get('is_bot') is False
                and member.get('status') in {'creator', 'administrator'})


def management_permissions(uid, chat_id, web_user=None):
    return authorization(uid, chat_id, web_user)[1]


def can_manage(uid, chat_id, web_user=None, permission=None):
    permissions = management_permissions(uid, chat_id, web_user)
    return permission in permissions if permission else bool(permissions)


def require_manager(topic, uid=None, web_user=None, permission='view_applications'):
    if topic.group.chat_id != topic.chat_id:
        raise BSTError('The selling location no longer matches its configured group.')
    source, permissions = authorization(uid, topic.chat_id, web_user)
    if permission not in permissions:
        raise BSTError('You do not have permission for this B/S/T action in the selected group.')
    return source


def set_delegate(topic, target, permissions, uid=None, web_user=None):
    source, allowed = authorization(uid, topic.chat_id, web_user)
    target = telegram_id(target)
    permissions = expand_permissions(permissions)
    grant = db.session.get(BSTGroupDelegate, (topic.group_id, target))
    existing = expand_permissions(grant.permissions) if grant else set()
    if 'delegate' not in allowed or not (permissions | existing) <= allowed or topic.group.chat_id != topic.chat_id:
        raise BSTError('You can only manage delegate permissions you hold in this group.')
    if permissions:
        if grant is None:
            grant = BSTGroupDelegate(group_id=topic.group_id, telegram_user_id=target)
            db.session.add(grant)
        grant.permissions = sorted(permissions)
    elif grant is not None:
        db.session.delete(grant)
    event(topic, 'delegate_permissions', uid=uid, web_user=web_user,
          details={'target': target, 'permissions': sorted(permissions)}, source=source)
    db.session.commit()


def bot_permissions(chat_id: str) -> tuple[set[str] | None, DeliveryOutcome]:
    ok, response = _telegram_api_post('getMe', {})
    if not ok:
        return None, DeliveryOutcome.from_response(ok, response)
    me = response.get('result')
    if not isinstance(me, dict) or not me.get('id'):
        return None, DeliveryOutcome(False, 'bot_identity_unverified')
    ok, response = _telegram_api_post('getChatMember', {'chat_id': str(chat_id), 'user_id': me['id']})
    if not ok:
        return None, DeliveryOutcome.from_response(ok, response)
    member = response.get('result')
    if not isinstance(member, dict):
        return None, DeliveryOutcome(False, 'bot_membership_unverified')
    rights = {'can_delete_messages', 'can_manage_tags'}
    if member.get('status') != 'creator':
        rights = {right for right in rights if member.get('status') == 'administrator' and member.get(right) is True}
    return rights, DeliveryOutcome.from_response(ok, response)


def check_bot_permissions(chat_id):
    rights, outcome = bot_permissions(chat_id)
    if rights is None:
        raise BSTError(f'Unable to verify the bot’s group permissions ({outcome.code}). Check Telegram configuration.')
    if 'can_delete_messages' not in rights:
        raise BSTError('The bot must be a group administrator with Delete Messages permission before enabling BST.')


def event(topic, action, vendor=None, uid=None, web_user=None, details=None, *, source=None):
    if vendor is not None and vendor.group_id != topic.group_id:
        raise BSTError('The seller belongs to another group.')
    actor = web_user if web_user is not None else linked_admin(uid) if uid else None
    details = dict(details or {})
    if source:
        details.update(authorization_source=source, group_id=topic.group_id)
    item = BSTEvent(topic_id=topic.id, vendor_id=vendor.id if vendor else None, action=action,
                    actor_telegram_id=str(uid) if uid else None, actor_gtm_id=actor.id if actor else None,
                    details=details or {})
    db.session.add(item)
    db.session.flush()
    return item


def start_link(topic, prefix):
    username = str(_get_config('telegram_bot_username') or '').strip().lstrip('@')
    return f'https://t.me/{username}?start={prefix}_{topic.code}' if username else None


def topic_link(topic, admin=False):
    return start_link(topic, 'bsa' if admin else 'bst')


def message_location(message):
    chat = message.get('chat') or {}
    if chat.get('type') not in {'group', 'supergroup'} or chat.get('id') is None:
        return None
    if chat['type'] == 'group' or chat.get('is_forum') is False:
        return str(chat['id']), 0
    thread = message.get('message_thread_id')
    return str(chat['id']), thread if thread is not None else (1 if chat.get('is_forum') else 0)


def topic_for_message(message, *, enabled=False):
    location = message_location(message)
    if not location:
        return None
    chat_id, thread_id = location
    query = BSTTopic.query.filter_by(chat_id=chat_id, thread_id=thread_id)
    return query.filter_by(enabled=True).first() if enabled else query.first()


def outgoing_thread(topic):
    return topic.thread_id if topic.thread_id > 1 else None


def save_topic(chat_id, thread_id, name, values, enabled, topic=None, version=None, uid=None, web_user=None):
    chat_id = str(chat_id or '').strip()
    if not chat_id.startswith('-') or not chat_id[1:].isascii() or not chat_id[1:].isdigit() or len(chat_id) > 20:
        raise BSTError('Use the numeric Telegram group Chat ID (starting with -).')
    chat_id = str(int(chat_id))
    if chat_id == '0':
        raise BSTError('Use the numeric Telegram group Chat ID (starting with -).')
    try:
        thread_id = int(thread_id)
    except (TypeError, ValueError):
        raise BSTError('Enter 0 for an ordinary group, 1 for General, or a positive forum topic ID.') from None
    if thread_id < 0:
        raise BSTError('Enter 0 for an ordinary group, 1 for General, or a positive forum topic ID.')
    source, permissions = authorization(uid, chat_id, web_user)
    if 'manage_topics' not in permissions and (topic is None or 'listing_rules' not in permissions
                                               or topic.enabled != enabled or topic.name != str(name or '').strip()):
        raise BSTError('You must administer the selected group.')
    values = validate_options(values)
    if 'listing_rules' not in permissions and values != (options(topic) if topic else validate_options({})):
        raise BSTError('You do not have permission to change listing rules.')
    if not str(name or '').strip() or len(str(name)) > 160:
        raise BSTError('Enter a topic label (maximum 160 characters).')
    if enabled:
        if not str(_get_config('telegram_bot_username') or '').strip().lstrip('@'):
            raise BSTError('Configure the Telegram bot username in GTM before enabling BST application links.')
    if enabled or (topic is None and not BSTGroup.query.filter_by(chat_id=chat_id).first()):
        check_bot_permissions(chat_id)
    if topic is None:
        if BSTTopic.query.filter_by(chat_id=chat_id, thread_id=thread_id).first():
            raise BSTError('That group/topic is already configured. Open its existing settings.')
        try:
            with db.session.begin_nested():
                group = BSTGroup.query.filter_by(chat_id=chat_id).first()
                if group is None:
                    group = BSTGroup(chat_id=chat_id)
                topic = BSTTopic(group=group, chat_id=chat_id, thread_id=thread_id, name=name.strip(),
                                 code=secrets.token_urlsafe(18), options=values, enabled=enabled)
                db.session.add(topic)
                db.session.flush()
        except IntegrityError:
            db.session.rollback()
            raise BSTError('That group/topic was just configured by another admin. Reopen its settings.') from None
    else:
        if (topic.chat_id, topic.thread_id) != (chat_id, thread_id):
            raise BSTError('Create a new policy to configure a different group/topic.')
        changed = db.session.execute(update(BSTTopic).where(BSTTopic.id == topic.id, BSTTopic.version == version).values(
            name=name.strip(), options=values, enabled=enabled, version=BSTTopic.version + 1))
        if not changed.rowcount:
            raise BSTError('Topic settings changed. Reload before saving.')
        db.session.refresh(topic)
    event(topic, 'configure', uid=uid, web_user=web_user, details={'enabled': enabled, 'options': values}, source=source)
    db.session.commit()
    return topic


def get_vendor(topic, uid, username=None):
    uid = telegram_id(uid)
    vendor = group_vendors(topic).filter_by(telegram_user_id=uid).first()
    if vendor is None:
        vendor = BSTVendor(group_id=topic.group_id, topic_id=topic.id, telegram_user_id=uid, username=username)
        db.session.add(vendor)
        try:
            db.session.commit()
        except IntegrityError:
            db.session.rollback()
            vendor = group_vendors(topic).filter_by(telegram_user_id=uid).one()
    return vendor


def group_vendors(topic):
    return BSTVendor.query.filter_by(group_id=topic.group_id)


def set_approval_mode(topic, mode, uid=None, web_user=None):
    source = require_manager(topic, uid, web_user, permission='applications')
    if mode not in {'formal', 'simple'}:
        raise BSTError('Select a supported seller approval mode.')
    topic.group.approval_mode = mode
    event(topic, 'approval_mode', uid=uid, web_user=web_user, details={'mode': mode}, source=source)
    db.session.commit()


def group_requires_verification(vendor):
    return applications.definition(vendor.group)['verify_email'] or any(options(topic)['verify_email']
               for topic in BSTTopic.query.filter_by(group_id=vendor.group_id, enabled=True))


def change_vendor(vendor, version, **values):
    changed = db.session.execute(update(BSTVendor).where(BSTVendor.id == vendor.id, BSTVendor.version == version).values(
        **values, version=BSTVendor.version + 1))
    if not changed.rowcount:
        raise BSTError('This application changed or was already reviewed. Reopen it before continuing.')
    db.session.refresh(vendor)


def save_answer(vendor, field, value, version):
    if vendor.status == 'pending':
        raise BSTError('Withdraw your application from review before editing it.')
    if vendor.status == 'revoked':
        raise BSTError('Approval was revoked. An admin must restore it before you can reapply.')
    draft = dict(vendor.draft or {})
    questions = applications.questions(vendor.group)
    if field == 'email' and field not in questions and group_requires_verification(vendor):
        questions[field] = 'Email'
    draft[field] = validate_answer(field, value, questions)
    status = vendor.status if vendor.status in {'changes', 'denied'} else (
        'approved' if vendor.is_approved and vendor.group.approval_mode == 'simple' else 'draft')
    change_vendor(vendor, version, draft=draft, status=status, verification={} if field == 'email' else vendor.verification)
    db.session.commit()


def acknowledge_rules(vendor, revision, version):
    if vendor.status == 'pending':
        raise BSTError('Withdraw your application from review before changing it.')
    if vendor.status == 'revoked' or revision != vendor.group.application_revision or not applications.definition(vendor.group)['rules']:
        raise BSTError('The rules changed. Reopen the application before acknowledging them.')
    change_vendor(vendor, version, draft=dict(vendor.draft, rules_ack=revision))
    db.session.commit()


def withdraw(vendor, version, uid):
    if vendor.telegram_user_id != str(uid) or vendor.status != 'pending':
        raise BSTError('This application is no longer available to withdraw.')
    change_vendor(vendor, version, status='draft', submitted_at=None)
    event(vendor.topic, 'withdraw_application', vendor, uid=uid, details={'revision': version})
    db.session.commit()


def notices(item, vendor, admins=False, text='', permission='view_applications'):
    subject = 'Private B/S/T report' if permission == 'reports' else f'BST: {vendor.draft.get("vendor_name") or vendor.telegram_user_id}'[:160]
    if admins:
        link = public_url('bst.vendor_detail', vendor_id=vendor.id)
        body = f'{text}\nTopic: {vendor.topic.name}'
        if link:
            body += f'\nReview in GTM: {link}'
        body += '\nOpen /bstadmin in Telegram.'
        # Group admins who have linked a regular GTM profile can use their
        # configured notification channel too; no GTM admin promotion is needed.
        ok, response = _telegram_api_post('getChatAdministrators', {'chat_id': vendor.topic.chat_id})
        members = response.get('result') if ok else None
        group_admin_ids = {str(member.get('user', {}).get('id')) for member in members
                           if isinstance(member, dict) and not member.get('user', {}).get('is_bot')} if isinstance(members, list) else set()
        delegates = {grant.telegram_user_id for grant in BSTGroupDelegate.query.filter_by(group_id=vendor.group_id)
                     if permission in expand_permissions(grant.permissions)}
        item.details = dict(item.details, notice_permission=permission)
        recipients = User.query.filter(User.is_active.is_(True), User.telegram_user_id.isnot(None),
                                       or_(User.is_admin.is_(True), User.telegram_user_id.in_(group_admin_ids | delegates))).all()
        for admin in recipients:
            if admin.telegram_user_id:
                db.session.add(BSTNotice(event_id=item.id, recipient=f'gtm:{admin.id}', subject=subject, body=body))
        for uid in delegates - {str(admin.telegram_user_id) for admin in recipients}:
            db.session.add(BSTNotice(event_id=item.id, recipient=f'tga:{uid}', subject=subject, body=body))
    else:
        db.session.add(BSTNotice(event_id=item.id, recipient=f'tg:{vendor.telegram_user_id}', subject=subject,
                                body=seller_notice_body(vendor, text)))


def seller_notice_body(vendor, text):
    from .bst_review_alerts import review_link

    link = review_link('bsrself', vendor.id)
    action = f'Open your application: {link}' if link else 'Open /bst to view your application.'
    return f'{vendor.topic.name}: {text}\n{action}'


def submit(vendor, version):
    if vendor.group.approval_mode != 'formal':
        raise BSTError('This group uses direct administrator approval.')
    if not BSTTopic.query.filter_by(group_id=vendor.group_id, enabled=True).first():
        raise BSTError('This BST group has no enabled selling topics.')
    if vendor.status == 'revoked':
        raise BSTError('Only an admin can restore revoked approval.')
    if vendor.status == 'pending':
        raise BSTError('This application is already awaiting review.')
    config = applications.definition(vendor.group)
    draft = applications.validate(vendor.draft, config)
    if 'email' not in draft and vendor.draft.get('email') and group_requires_verification(vendor):
        draft['email'] = validate_answer('email', vendor.draft['email'])
    revision = vendor.group.application_revision
    if config['rules'] and vendor.draft.get('rules_ack') != revision:
        raise BSTError('Read and acknowledge the current group rules first.')
    email_verified = bool(draft.get('email') and vendor.verified_email == draft['email'])
    if config['verify_email'] and not email_verified:
        raise BSTError('Verify your email before submitting this application.')
    if config['rules']:
        draft['rules_ack'] = revision
    change_vendor(vendor, version, draft=draft, status='pending', submitted_at=datetime.utcnow(), reason=None,
                  application_revision=revision)
    item = event(vendor.topic, 'submit', vendor, uid=vendor.telegram_user_id, details={
        'revision': vendor.version, 'profile': draft, 'definition': config, 'application_revision': revision,
        'email_verified': email_verified,
    })
    from .bst_review_alerts import prepare_submission
    prepare_submission(item, vendor)
    db.session.commit()


def active_suspensions(vendor, now=None):
    now = now or datetime.utcnow()
    return BSTSuspension.query.filter(
        BSTSuspension.vendor_id == vendor.id, BSTSuspension.lifted_at.is_(None),
        or_(BSTSuspension.ends_at.is_(None), BSTSuspension.ends_at > now),
    ).order_by(BSTSuspension.id)


def sync_suspension_summary(vendor):
    active = active_suspensions(vendor).all()
    vendor.suspended = bool(active)
    vendor.suspended_until = (max(record.ends_at for record in active)
                              if active and all(record.ends_at for record in active) else None)


def add_suspension(vendor, reason, ends_at):
    record = BSTSuspension(vendor_id=vendor.id, reason=reason, ends_at=ends_at)
    db.session.add(record)
    db.session.flush()
    sync_suspension_summary(vendor)
    return record.id


def review_message(vendor, action, reason='', requested_fields=()):
    labels = {key: label for key, label, *_ in applications.review(vendor)['fields']}
    if requested_fields and (action != 'changes' or not set(requested_fields) <= labels.keys()):
        raise BSTError('Select fields from this application to request changes.')
    text = {
        'approve': 'Your profile update was approved.' if vendor.is_approved else 'Your seller application was approved for this group.',
        'deny': 'Your profile update was denied.' if vendor.is_approved else 'Your seller application was denied.',
        'changes': 'Changes are required before your application can be reviewed again.',
    }[action]
    if action in {'deny', 'changes'}:
        text += ' Open your application to revise and resubmit.'
        if vendor.is_approved:
            text += ' Your previously approved listing information remains active.'
    if requested_fields:
        text += '\nFields to revise: ' + ', '.join(labels[key] for key in dict.fromkeys(requested_fields))
    return text + (f'\nReason: {reason}' if reason else '')


def decide(vendor, action, version, reason='', uid=None, web_user=None, suspension_hours=None, suspension_id=None,
           *, requested_fields=()):
    reason = str(reason or '').strip()
    if action not in DECISION_PERMISSIONS:
        raise BSTError('Unknown decision.')
    source = require_manager(vendor.topic, uid, web_user, permission=DECISION_PERMISSIONS[action])
    if len(reason) > 2000 or (action != 'approve' and not reason):
        raise BSTError('Provide an applicant-visible reason (maximum 2000 characters).')
    values = {'reason': reason}
    reviewing = action in {'approve', 'deny', 'changes'}
    if reviewing and vendor.status != 'pending':
        raise BSTError('This application is no longer awaiting review.')
    applicant_message = review_message(vendor, action, reason, requested_fields) if reviewing else None
    if action == 'approve':
        review = applications.review(vendor)
        config = review['config']
        data = applications.validate(review['values'], config)
        if 'email' not in data and review['values'].get('email'):
            data['email'] = validate_answer('email', review['values']['email'])
        verified = review['email_verified']
        if config['verify_email'] and not verified:
            raise BSTError('The applicant must verify this email before approval.')
        data['email_verified'] = verified
        values.update(status='approved', is_approved=True, approved=data, approved_at=vendor.approved_at or datetime.utcnow())
    elif action == 'deny':
        values['status'] = 'denied'
    elif action == 'changes':
        values['status'] = 'changes'
    elif action == 'revoke':
        if not vendor.is_approved:
            raise BSTError('This vendor has no active approval to revoke.')
        values.update(status='revoked', is_approved=False)
    elif action == 'restore':
        if vendor.status != 'revoked' or not vendor.approved:
            raise BSTError('Only a previously approved, revoked vendor can be restored.')
        values.update(status='approved', is_approved=True)
    elif action == 'suspend':
        if suspension_hours is not None and not 1 <= suspension_hours <= 24 * 365:
            raise BSTError('Enter a suspension of 1 to 8,760 hours or leave the duration blank.')
        expiry = datetime.utcnow() + timedelta(hours=suspension_hours) if suspension_hours else None
    elif action == 'reinstate':
        active = active_suspensions(vendor)
        if suspension_id is not None:
            active = active.filter(BSTSuspension.id == suspension_id)
        pending = active.limit(2).all()
        if len(pending) != 1:
            raise BSTError('Choose one active suspension to lift.' if pending else 'This suspension is already inactive.')
        suspension_id = pending[0].id
    change_vendor(vendor, version, **values)
    if action == 'suspend':
        suspension_id = add_suspension(vendor, reason, expiry)
    elif action == 'reinstate':
        pending[0].lifted_at = datetime.utcnow()
        sync_suspension_summary(vendor)
    from .bst_tags import schedule
    schedule(vendor)
    item = event(vendor.topic, action, vendor, uid, web_user,
                 {'reason': reason, 'profile': vendor.approved if action == 'approve' else vendor.draft if action in {'deny', 'changes'} else {},
                  'requested_fields': list(dict.fromkeys(requested_fields)),
                  'revision': vendor.version, 'suspension_id': suspension_id,
                  'suspended_until': vendor.suspended_until.isoformat() if vendor.suspended_until else None},
                 source=source)
    text = applicant_message or {'revoke': 'Your vendor approval was revoked.',
            'restore': 'Your vendor approval was restored.', 'suspend': 'Your seller privileges were suspended.',
            'reinstate': 'One suspension was lifted. A separate suspension is still active.' if vendor.suspension_active
            else 'Your seller suspension was lifted.'}[action]
    notices(item, vendor, text=text + (f' Reason: {reason}' if reason and not reviewing else ''))
    db.session.commit()


def preapprove(topic, target_uid, data, uid=None, web_user=None):
    source = require_manager(topic, uid, web_user, permission='preapprove')
    target_uid = telegram_id(target_uid)
    data = applications.validate(data, applications.definition(topic.group)) if topic.group.approval_mode == 'formal' else {
        'vendor_name': validate_answer('vendor_name', data.get('vendor_name') or target_uid)
    } | {field: validate_answer(field, data[field]) for field in FIELDS if field != 'vendor_name' and data.get(field)}
    vendor = group_vendors(topic).filter_by(telegram_user_id=target_uid).first()
    approved = dict(data, email_verified=False)
    if vendor and topic.group.approval_mode == 'simple' and vendor.status == 'draft' and not vendor.is_approved:
        change_vendor(vendor, vendor.version, status='approved', is_approved=True, approved=approved,
                      draft=dict(vendor.draft, **data), approved_at=datetime.utcnow())
    elif vendor:
        raise BSTError('A vendor/application already exists for this Telegram ID. Manage that record instead.')
    else:
        vendor = BSTVendor(group_id=topic.group_id, topic_id=topic.id, telegram_user_id=target_uid, draft=data,
                           approved=approved, status='approved', is_approved=True,
                           approved_at=datetime.utcnow())
        db.session.add(vendor)
        try:
            db.session.flush()
        except IntegrityError:
            db.session.rollback()
            raise BSTError('That vendor was just created by another admin. Open the existing record.') from None
    from .bst_tags import schedule
    schedule(vendor)
    item = event(topic, 'preapprove', vendor, uid, web_user, {'profile': data}, source=source)
    notices(item, vendor, text='An admin created and approved your vendor record. '
            + ('Verify your email in /bst before posting.' if options(topic)['verify_email'] else 'You may post compliant listings.'))
    db.session.commit()
    return vendor


def eligible(vendor, topic=None):
    return bool(vendor and vendor.is_approved and vendor.status != 'revoked' and not vendor.suspension_active and
                (topic is None or vendor.group_id == topic.group_id) and
                (not options(topic or vendor.topic)['verify_email'] or vendor.approved.get('email_verified')))


def send_verification(vendor):
    if vendor.status == 'pending':
        raise BSTError('Withdraw your application from review before changing it.')
    email = validate_answer('email', (vendor.draft or {}).get('email'))
    state = vendor.verification or {}
    now = datetime.utcnow()
    if state.get('sent_at') and datetime.fromisoformat(state['sent_at']) > now - timedelta(seconds=60):
        raise BSTError('Wait one minute before requesting another verification email.')
    code = f'{secrets.randbelow(1000000):06d}'
    salt = secrets.token_hex(16)
    vendor.verification = {'hash': hashlib.sha256((salt + code).encode()).hexdigest(), 'salt': salt,
                           'email': email, 'expires': (now + timedelta(minutes=15)).isoformat(),
                           'sent_at': now.isoformat(), 'attempts': 0}
    db.session.commit()
    recipient = SimpleNamespace(email=email, username=vendor.draft.get('vendor_name', 'BST applicant'))
    sent = send_mailjet_message(recipient, 'Verify your BST email',
                               f'Your BST email verification code is {code}. It expires in 15 minutes. '
                               'Enter it in the Telegram bot. If you did not request this, ignore this email.')
    if not sent:
        append_notification_log(f'bst: verification email failed vendor={vendor.id}')
        raise BSTError('Email delivery failed. Ask an admin to check GTM email settings, then retry after one minute.')


def verify_email(vendor, code):
    # Lock across code checks to enforce the attempt budget under concurrency.
    vendor = BSTVendor.query.filter_by(id=vendor.id).with_for_update().populate_existing().one()
    if vendor.status == 'pending':
        raise BSTError('Withdraw your application from review before changing it.')
    state = dict(vendor.verification or {})
    if not state or state.get('attempts', 0) >= 5 or datetime.fromisoformat(state['expires']) < datetime.utcnow():
        raise BSTError('Verification expired or too many attempts. Request a new code.')
    if state['email'] != vendor.draft.get('email'):
        raise BSTError('Email changed. Request a new code.')
    state['attempts'] = state.get('attempts', 0) + 1
    vendor.verification = state
    digest = hashlib.sha256((state['salt'] + str(code).strip()).encode()).hexdigest()
    valid = secrets.compare_digest(digest, state['hash'])
    if valid:
        vendor.verified_email = state['email']
        vendor.verification = {}
        if vendor.approved.get('email') == state['email'] or (
                vendor.is_approved and not vendor.approved.get('email')):
            vendor.approved = dict(vendor.approved, email=state['email'], email_verified=True)
    db.session.commit()
    if not valid:
        raise BSTError('Incorrect verification code. You have at most five attempts per code.')


def conversation(uid, state=None):
    row = db.session.get(BSTConversation, str(uid))
    if state is None:
        return row.state if row and row.expires_at > datetime.utcnow() else {}
    if row is None:
        row = BSTConversation(telegram_user_id=str(uid))
        db.session.add(row)
    row.state = state
    row.expires_at = datetime.utcnow() + timedelta(days=1)
    db.session.commit()
    return state


def _notice_notification_outcome(admin, channel, row, email_body):
    code = send_notification_message(
        admin, channel, row.subject, row.body, email_body=email_body,
        report_outcome=True, discord_event_key=f'bst-notice:{row.id}' if channel == 'discord' else None,
    )
    if code == 'deferred':
        return DeliveryOutcome(False, 'busy')
    return DeliveryOutcome(code in {'queued', 'accepted', 'delivered'}, code)


def _reviewer_delivery_authority(topic, uid, permission, *, instance_admin=False):
    if topic is None:
        return DeliveryOutcome(False, 'recipient_not_authorized')
    if instance_admin:
        return DeliveryOutcome(True, 'authorized')
    ok, response = _telegram_api_post('getChatMember', {'chat_id': topic.chat_id, 'user_id': int(uid)})
    if ok:
        allowed = member_can_receive(topic, uid, response.get('result'), permission)
        return DeliveryOutcome(allowed, 'authorized' if allowed else 'recipient_not_authorized')
    outcome = DeliveryOutcome.from_response(False, response)
    return DeliveryOutcome(False, 'busy') if outcome.uncertain else outcome


def deliver_notices():
    from . import bst_review_alerts as alerts

    now = datetime.utcnow()
    alerts.discover_linked_native_reviewers(now)
    alerts.prepare_due_digests(now)
    now = datetime.utcnow()
    BSTNotice.query.filter(
        BSTNotice.complete.is_(False), BSTNotice.started_at.isnot(None), BSTNotice.next_attempt_at <= now,
    ).update({'complete': True, 'delivery_error': 'worker_interrupted'}, synchronize_session=False)
    db.session.commit()
    rows = BSTNotice.query.filter(
        BSTNotice.complete.is_(False), BSTNotice.started_at.is_(None), BSTNotice.next_attempt_at <= now,
    ).order_by(BSTNotice.id).limit(30).all()
    for row in rows:
        claimed = db.session.execute(update(BSTNotice).where(BSTNotice.id == row.id, BSTNotice.complete.is_(False),
            BSTNotice.started_at.is_(None), BSTNotice.next_attempt_at <= now).values(
                started_at=datetime.utcnow(), next_attempt_at=datetime.utcnow() + timedelta(minutes=10)))
        db.session.commit()
        if not claimed.rowcount:
            continue
        db.session.refresh(row)
        result = DeliveryOutcome(False, 'provider_rejected')
        sending = False
        try:
            reminder = row.recipient.startswith('reminder:')
            kind, recipient = row.recipient.removeprefix('reminder:').split(':', 1)
            source_event = db.session.get(BSTEvent, row.event_id)
            expiry = timedelta(days=4 if reminder else 1)
            if not source_event or source_event.created_at < now - expiry:
                result = DeliveryOutcome(False, 'expired')
            elif kind == 'gtm':
                admin = db.session.get(User, int(recipient))
                topic = db.session.get(BSTTopic, source_event.topic_id)
                if not admin or not admin.is_active or not admin.telegram_user_id or not topic:
                    result = DeliveryOutcome(False, 'recipient_not_authorized')
                else:
                    permission = source_event.details.get('notice_permission', 'view_applications')
                    result = _reviewer_delivery_authority(topic, admin.telegram_user_id, permission,
                                                         instance_admin=admin.is_admin)
                    if result.delivered and not alerts.notice_allowed(source_event, topic, admin.telegram_user_id, reminder, now):
                        result = DeliveryOutcome(False, 'review_alert_superseded')
                    elif result.delivered:
                        email_body = html.escape(row.body).replace('\n', '<br>')
                        channel = admin.notification_channel or 'email'
                        sending = True
                        if channel == 'telegram':
                            chat_id = telegram_private_destination(admin)
                            result = (DeliveryOutcome.from_response(*_telegram_api_post(
                                'sendMessage', {'chat_id': chat_id, 'text': row.body}, personal=True,
                                require_private_interaction=True,
                            )) if chat_id else DeliveryOutcome(False, 'destination_not_started'))
                            if not (result.delivered or result.deferred or result.uncertain):
                                result = _notice_notification_outcome(admin, 'email', row, email_body)
                        else:
                            result = _notice_notification_outcome(admin, channel, row, email_body)
            elif kind == 'tga':
                topic = db.session.get(BSTTopic, source_event.topic_id)
                permission = source_event.details.get('notice_permission', 'view_applications')
                result = _reviewer_delivery_authority(topic, recipient, permission, instance_admin=bool(linked_admin(recipient)))
                if result.delivered:
                    if not alerts.notice_allowed(source_event, topic, recipient, reminder, now):
                        result = DeliveryOutcome(False, 'review_alert_superseded')
                    else:
                        sending = True
                        result = DeliveryOutcome.from_response(*_telegram_api_post(
                            'sendMessage', {'chat_id': recipient, 'text': row.body}, personal=True, require_private_interaction=True,
                        ))
            elif kind == 'tg' and recipient.isascii() and recipient.isdigit() and int(recipient) > 0:
                sending = True
                result = DeliveryOutcome.from_response(*_telegram_api_post(
                    'sendMessage', {'chat_id': recipient, 'text': row.body}, personal=True, require_private_interaction=True,
                ))
            else:
                result = DeliveryOutcome(False, 'recipient_not_authorized')
        except Exception as exc:
            db.session.rollback()
            if sending:
                result = DeliveryOutcome(False, 'uncertain')
            current_app.logger.error('BST notification delivery failed: notice=%s category=%s type=%s',
                                     row.id, result.code, type(exc).__name__)
        if not result.deferred:
            row.attempts += 1
        row.complete = not result.deferred and (result.code != 'provider_rejected' or row.attempts >= 5)
        row.started_at = None
        row.delivery_error = None if result.delivered else result.code
        if not result.delivered and row.complete:
            append_notification_log(f'bst: notification ended notice={row.id} category={result.code}')
        row.next_attempt_at = datetime.utcnow() + timedelta(seconds=max(1, result.retry_after or 60))
        db.session.commit()
    BSTConversation.query.filter(BSTConversation.expires_at < now).delete(synchronize_session=False)
    db.session.commit()


def member_can_receive(topic, uid, member, permission):
    if not isinstance(member, dict) or (member.get('user') or {}).get('is_bot'):
        return False
    if member.get('user') and str(member['user'].get('id')) != str(uid):
        return False
    if member.get('status') in {'creator', 'administrator'}:
        return True
    if member.get('status') != 'member' and not (member.get('status') == 'restricted' and member.get('is_member') is True):
        return False
    grant = db.session.get(BSTGroupDelegate, (topic.group_id, str(uid)))
    return bool(grant and permission in expand_permissions(grant.permissions))
