"""Private Telegram application and administration menus for BST."""
import secrets
from contextvars import ContextVar
from datetime import datetime, timedelta

from . import db
from .models import (BSTCooldownPool, BSTEvent, BSTGroupDelegate, BSTMembershipObservation, BSTSellerReport,
                     BSTSellerStrike, BSTTopic, BSTVendor, BSTVouch, User)
from . import bst_service as bst
from . import bst_reputation as rep
from . import bst_seller_moderation as seller_moderation
from . import bst_cooldowns as cooldowns
from . import bst_applications as applications
from . import bst_health as health
from . import bst_review_alerts as alerts
from .service_urls import public_url
from .notifications import (
    send_telegram_interactive_message, edit_telegram_message, delete_telegram_message_outcome, _telegram_api_post,
)

_menu_message = ContextVar('bst_menu_message', default=None)

def button(text, data):
    return {'text': text[:64], 'callback_data': 'bs:' + data}


def send(uid, text, rows=None, *, authorization=None, reuse_prompt=False):
    state = bst.conversation(uid)
    menu_id = _menu_message.get()
    markup = {'inline_keyboard': rows} if rows else None
    scope = {}
    if authorization:
        topic, permission = authorization
        scope = {'topic': topic.id, 'group': topic.group_id, 'permission': permission}
    workflow = {'kind': 'bst_admin_notice', 'user': str(uid), **scope} if scope else {'kind': 'plain'}
    if state:
        workflow = {'kind': 'bst_prompt', 'user': str(uid), 'state': state, **scope}
    if menu_id and rows and (not state or reuse_prompt):
        if state:
            state = bst.conversation(uid, dict(state, prompt_message_id=str(menu_id)))
            workflow['state'] = state
        if edit_telegram_message(uid, menu_id, text[:4096], markup,
                                 continuation=dict(workflow, bst_card_edit=True)):
            return menu_id
    message_id = send_telegram_interactive_message(uid, text[:4096], reply_markup=markup, continuation=workflow)
    if message_id and state:
        bst.conversation(uid, dict(state, prompt_message_id=str(message_id)))
    return message_id


def own_vendor(uid, vendor_id):
    vendor = db.session.get(BSTVendor, int(vendor_id))
    if vendor is None or vendor.telegram_user_id != str(uid):
        raise bst.BSTError('This application is not available to you.')
    return vendor


def admin_topic(uid, topic_id, permission=None):
    topic = db.session.get(BSTTopic, int(topic_id))
    if topic is None:
        raise bst.BSTError('Topic not found.')
    if not bst.can_manage(uid, topic.chat_id, permission=permission):
        raise bst.BSTError('You do not have permission for this B/S/T action in the selected group.')
    return topic


def home(uid):
    vendors = BSTVendor.query.filter_by(telegram_user_id=str(uid)).order_by(BSTVendor.created_at.desc()).limit(30).all()
    send(uid, 'Marketplace Center\nChoose a community or open your application.', [
        [button('My Communities', 'communities'), button('Administration', 'admins')]
    ] + [[button(f'{v.topic.name}: {v.status}', f'self:{v.id}')] for v in vendors])


def posting_status(vendor):
    if vendor.suspension_active:
        return 'Suspended in this group'
    if vendor.status == 'revoked':
        return 'Approval revoked'
    if not vendor.is_approved:
        return 'Group approval required'
    return 'Approved across this group, subject to each topic’s rules'


def answer_card(uid, title, fields, page, action, back, *, extra=(), authorization=None):
    blocks = [f'{label} ({"required" if required else "optional"})\n{value or "Not provided"}'
              for _, label, required, value, _ in fields]
    blocks.extend(extra)
    pages = []
    current = ''
    for block in blocks:
        for start in range(0, len(block), 1600):
            fragment = block[start:start + 1600]
            if current and len(current) + len(fragment) + 2 > 1700:
                pages.append(current)
                current = ''
            current = f'{current}\n\n{fragment}' if current else fragment
    pages.append(current or 'No answers yet.')
    page = max(0, min(page, len(pages) - 1))
    navigation = []
    if page:
        navigation.append(button('Previous', action(page - 1)))
    if page + 1 < len(pages):
        navigation.append(button('Next', action(page + 1)))
    rows = ([navigation] if navigation else []) + [[back]]
    send(uid, f'{title} · {page + 1}/{len(pages)}\n\n{pages[page]}', rows, authorization=authorization)


def applicant_card(uid, vendor, *, feedback=''):
    data = vendor.draft
    pending = vendor.status == 'pending'
    review = applications.review(vendor) if pending else None
    config = review['config'] if review else applications.definition(vendor.group)
    status = {'draft': 'Draft', 'changes': 'Changes requested', 'denied': 'Denied', 'revoked': 'Revoked',
              'approved': 'Approved', 'pending': 'Profile update awaiting review' if vendor.is_approved
              else 'Application awaiting review'}[vendor.status]
    text = f'Group seller application · {vendor.topic.name}\nApplication: {status}\nPosting: {posting_status(vendor)}'
    if feedback:
        text += f'\n{feedback}'
    if vendor.reason:
        text += f'\n\nReviewer’s reason: {vendor.reason}'
        if vendor.status == 'changes':
            decision = BSTEvent.query.filter_by(vendor_id=vendor.id, action='changes').order_by(BSTEvent.id.desc()).first()
            if decision and (keys := decision.details.get('requested_fields')):
                labels = applications.questions(vendor.group)
                text += '\nFields to revise: ' + ', '.join(labels.get(key, key) for key in keys)[:700]

    fields = config['questions']
    if review:
        data = review['values']
    missing = [(field, label) for field, label, required in fields if required and not data.get(field)]
    required_count = sum(required for _, _, required in fields)
    rules_due = config['rules'] and not (review['rules_acknowledged'] if review else
                                          data.get('rules_ack') == vendor.group.application_revision)
    verified = review['email_verified'] if review else bool(data.get('email') and vendor.verified_email == data['email'])
    email_available = config['verify_email'] or bst.group_requires_verification(vendor)
    formal = vendor.group.approval_mode == 'formal'
    if formal:
        text += f'\n\nRequired answers: {required_count - len(missing)}/{required_count}'
        if config['rules']:
            text += '\nGroup rules: ' + ('Acknowledgment needed' if rules_due else 'Acknowledged')
        if config['verify_email']:
            text += '\nApplication email: ' + ('Verified' if verified else 'Verification needed')
    if email_available and not config['verify_email']:
        text += '\nSome selling locations require a verified email.'

    rows = []
    if pending:
        rows.append([button('Withdraw to edit', f'withdraw:{vendor.id}:{vendor.version}')])
    elif vendor.status != 'revoked':
        if formal and missing:
            rows.append([button('Continue application', f'continue:{vendor.id}')])
        elif formal and rules_due:
            rows.append([button('Read and acknowledge rules', f'apprules:{vendor.id}')])
        elif email_available and not verified and (config['verify_email'] or vendor.is_approved):
            action = f'verify:{vendor.id}' if data.get('email') else f'edit:{vendor.id}:email'
            rows.append([button('Verify email', action)])
        if formal and not missing and not rules_due and (not config['verify_email'] or verified):
            label = 'Revise and resubmit' if vendor.status in {'changes', 'denied'} else 'Submit for review'
            if vendor.status != 'approved':
                rows.append([button(label, f'submit:{vendor.id}:{vendor.version}')])
        rows.append([button('Edit answers', f'fields:{vendor.id}')])
    rows.append([button('View application answers', f'answers:{vendor.id}:0')])
    if vendor.approved:
        rows.append([button('View approved information', f'approvedanswers:{vendor.id}:0')])
    if vendor.is_approved:
        rows.append([button('Where can I post?', f'posting:{vendor.id}:0')])
    rows.append([button('Seller tools', f'sellertools:{vendor.id}')])
    rows.append([button('My applications', 'home')])
    send(uid, text, rows)


def next_field(uid, vendor):
    missing = next(((field, label) for field, label, required in applications.definition(vendor.group)['questions']
                    if required and not vendor.draft.get(field)), None)
    if missing:
        field, label = missing
        bst.conversation(uid, {'mode': 'field', 'vendor_id': vendor.id, 'field': field, 'version': vendor.version,
                               'guided': True})
        send(uid, f'{vendor.topic.name}\nEnter {label.lower()}:', [[button('Back to application', f'self:{vendor.id}')]],
             reuse_prompt=True)
    else:
        bst.conversation(uid, {})
        applicant_card(uid, vendor)


def admin_home(uid):
    seen = set()
    rows = []
    for topic in BSTTopic.query.order_by(BSTTopic.group_id, BSTTopic.id):
        if topic.group_id in seen:
            continue
        seen.add(topic.group_id)
        if bst.can_manage(uid, topic.chat_id):
            rows.append([button(topic.name, f'admin:{topic.id}')])
    send(uid, 'Administration Center\nChoose a community. Run /bstsetup in a selling location to configure it.', rows[:80])


def admin_card(uid, topic):
    allowed = bst.management_permissions(uid, topic.chat_id)
    if not allowed:
        raise bst.BSTError('You do not have permission to manage this group.')
    rows = []
    if 'view_applications' in allowed:
        count = bst.group_vendors(topic).filter_by(status='pending').count()
        rows.extend([[button(f'Pending applications ({count})', f'list:{topic.id}:pending:0')],
                     [button('Approved vendors', f'list:{topic.id}:approved:0'), button('All vendors', f'list:{topic.id}:all:0')],
                     [button('Review alerts', f'reviewalerts:{topic.id}')]])
    if 'preapprove' in allowed:
        rows.append([button('Create and approve vendor', f'create:{topic.id}')])
    rows.append([button('Selling locations', f'locations:{topic.id}:0')])
    if allowed.intersection({'manage_topics', 'listing_rules'}):
        rows.append([button('Listing rules and activation', f'config:{topic.id}')])
    if 'manage_topics' in allowed:
        rows.append([button('Application link / Onboarding card', f'link:{topic.id}'),
                     button('Setup review', f'setup:{topic.id}')])
    if 'applications' in allowed:
        rows.append([button('Approval mode: ' + topic.group.approval_mode, f'mode:{topic.id}')])
    for key, label, permission in SETTINGS:
        if permission in allowed:
            rows.append([button(label, f'manage:{topic.id}:{key}')])
    if 'reports' in allowed:
        count = BSTSellerReport.query.join(BSTVendor).filter(
            BSTVendor.group_id == topic.group_id, BSTSellerReport.closed_at.is_(None)).count()
        rows.append([button(f'Open reports ({count})', f'reports:{topic.id}:0:open')])
    if 'reverse_strike' in allowed:
        count = seller_moderation.pending_appeals(topic.group_id).count()
        rows.append([button(f'Open strike appeals ({count})', f'groupappeals:{topic.id}:0')])
    if allowed.intersection({'audit', 'manage_topics'}):
        rows.append([button('Integration health', f'bsthealth:{topic.id}')])
    if 'delegate' in allowed:
        rows.append([button('Delegate group permissions', f'delegate:{topic.id}')])
    rows.append([button('Communities', 'admins'), button('Home', 'home')])
    send(uid, f'Administration Center · {topic.name}\nChat: {topic.chat_id} / Topic: {topic.thread_id}\n'
         f'Enforcement: {"Enabled" if topic.enabled else "Disabled"}', rows, authorization=(topic, None))


def config_card(uid, topic):
    allowed = bst.management_permissions(uid, topic.chat_id)
    values = bst.options(topic)
    rows = [[button(f'{"ON" if values[key] else "OFF"}: {label}', f'toggle:{topic.id}:{key}:{topic.version}')]
            for key, (label, _) in bst.OPTIONS.items()] if 'listing_rules' in allowed else []
    if 'manage_topics' in allowed:
        rows.insert(0, [button('Disable enforcement' if topic.enabled else 'Enable enforcement', f'toggle:{topic.id}:enabled:{topic.version}')])
        rows.append([button('Rename topic label', f'rename:{topic.id}')])
    rows.append([button('Back', f'admin:{topic.id}')])
    send(uid, f'{topic.name}: topic settings\nOnly approved vendors may post. Approval never bypasses these rules. '
         'Dependent options must be configured together: enable photos before albums, and captions before requiring captions.', rows)


def review_receipt(uid, vendor, page, text, *, has_next=True):
    page = max(0, page)
    navigation = [button('Back to queue', f'list:{vendor.topic_id}:pending:{page}')]
    if has_next:
        navigation.insert(0, button('Next pending', f'nextreview:{vendor.id}:{page}'))
    rows = [navigation]
    rows.append([button('View seller', f'view:{vendor.id}:{page}')])
    send(uid, text, rows, authorization=(vendor.topic, 'view_applications'))


def admin_vendor_card(uid, vendor, page=-1, *, management=False):
    allowed = bst.management_permissions(uid, vendor.group.chat_id)
    if 'view_applications' not in allowed:
        send(uid, 'Seller administration', [[button('Back', f'admin:{vendor.topic_id}')]])
        return
    review = applications.review(vendor)
    name = review['values'].get('vendor_name') or f'Seller #{vendor.id}'
    text = f'{name} · {vendor.topic.name}\nApplication: {vendor.status.title()}\nPosting: {posting_status(vendor)}'
    rows = []
    if not management:
        if vendor.status == 'pending':
            text += '\nProfile update' if vendor.is_approved else '\nFirst application'
            if vendor.submitted_at:
                text += f' · Submitted {vendor.submitted_at:%Y-%m-%d %H:%M} UTC'
            if review['config']['rules']:
                text += '\nRules acknowledgment: ' + ('Recorded' if review['rules_acknowledged'] else 'Missing')
            if review['config']['verify_email'] or review['values'].get('email'):
                text += '\nEmail: ' + ('Verified' if review['email_verified'] else 'Unverified')
            if vendor.approved:
                changed = [label[:75] for _, label, _, submitted, approved in review['fields'] if submitted != approved]
                text += '\nChanged answers: ' + (', '.join(changed) or 'None')
            for action, label in [('approve', 'Approve profile update' if vendor.is_approved else 'Approve seller'),
                                  ('changes', 'Request changes'), ('deny', 'Deny application')]:
                if bst.DECISION_PERMISSIONS[action] in allowed:
                    rows.append([button(label, f'decide:{vendor.id}:{action}:{vendor.version}:{page}')])
        rows.append([button('Application answers', f'details:{vendor.id}:0:{page}:new')])
        if vendor.approved:
            rows.append([button('Approved profile', f'details:{vendor.id}:0:{page}:old')])
        if vendor.reason:
            text += f'\nLast reviewer’s reason: {vendor.reason[:600]}'
        rows.append([button('Seller management', f'sellermanage:{vendor.id}:{page}')])
        if page >= 0:
            rows.append([button('Back to queue', f'list:{vendor.topic_id}:pending:{page}')])
        else:
            rows.append([button('Administration', f'admin:{vendor.topic_id}')])
        send(uid, text, rows, authorization=(vendor.topic, 'view_applications'))
        return
    if vendor.is_approved and 'revoke' in allowed:
        rows.append([button('Revoke approval', f'decide:{vendor.id}:revoke:{vendor.version}')])
    if vendor.status == 'revoked' and 'revoke' in allowed:
        rows.append([button('Restore approval', f'decide:{vendor.id}:restore:{vendor.version}')])
    if vendor.suspension_active and 'reinstate' in allowed:
        rows.append([button('Active suspensions', f'suspensions:{vendor.id}')])
    if vendor.is_approved and 'suspend' in allowed:
        rows.append([button('Suspend seller', f'decide:{vendor.id}:suspend:{vendor.version}')])
    if allowed.intersection({'warning', 'strike', 'reverse_strike'}):
        rows.append([button('Warnings and strikes', f'discipline:{vendor.id}:0')])
    if 'vouches' in allowed:
        rows.append([button('Review vouch history', f'vouchadmin:{vendor.id}:0')])
    if 'audit' in allowed:
        rows.append([button('Audit history', f'audit:{vendor.id}:0')])
    if 'reset_cooldowns' in allowed:
        rows.append([button('Seller cooldown adjustments', f'sellerpools:{vendor.id}')])
    rows.append([button('Back to review', f'view:{vendor.id}:{page}')])
    send(uid, text, rows, authorization=(vendor.topic, 'view_applications'))


def review_confirmation(uid, vendor, state):
    reason = state.get('reason', '')
    action = state['action']
    fields = state.get('fields', [])
    text = bst.seller_notice_body(vendor, bst.review_message(vendor, action, reason, fields))
    rows = []
    if action == 'changes':
        for key, label, _, _, _ in applications.review(vendor)['fields']:
            mark = '✓ ' if key in fields else ''
            rows.append([button(mark + label, f"reviewfield:{vendor.id}:{state['token']}:{key}")])
    rows.extend([[button('Confirm decision', f"reviewconfirm:{vendor.id}:{state['token']}")],
                 [button('Cancel', f"view:{vendor.id}:{state['queue_page']}")]])
    send(uid, f'Confirm decision · {vendor.topic.name}\n\nMessage to applicant:\n{text}', rows, reuse_prompt=True,
         authorization=(vendor.topic, bst.DECISION_PERMISSIONS[action]))


def vendor_list(uid, topic, kind, page):
    page = max(0, min(1000, page))
    query = bst.group_vendors(topic)
    if kind == 'approved':
        query = query.filter_by(is_approved=True)
    elif kind == 'pending':
        query = query.filter_by(status='pending')
        page = min(page, max(0, (query.count() - 1) // 8))
    elif kind != 'all':
        raise bst.BSTError('Unknown vendor filter.')
    order = applications.pending_order() if kind == 'pending' else (BSTVendor.created_at, BSTVendor.id)
    vendors = query.order_by(*order).offset(page * 8).limit(9).all()
    rows = []
    for vendor in vendors[:8]:
        label = vendor.draft.get('vendor_name') or vendor.telegram_user_id
        if kind == 'pending':
            age = max(0, int((datetime.utcnow() - (vendor.submitted_at or vendor.created_at)).total_seconds()) // 3600)
            review = applications.review(vendor)
            stage = 'Update' if vendor.is_approved else 'New'
            verification = 'Verified' if review['email_verified'] else 'Email needed' if review['config']['verify_email'] else ''
            label = ' · '.join(filter(None, (stage, f'{age}h', verification, label)))
        rows.append([button(label, f'view:{vendor.id}:{page if kind == "pending" else -1}')])
    navigation = []
    if page:
        navigation.append(button('Previous', f'list:{topic.id}:{kind}:{page - 1}'))
    if len(vendors) > 8:
        navigation.append(button('Next', f'list:{topic.id}:{kind}:{page + 1}'))
    if navigation:
        rows.append(navigation)
    rows.append([button('Back', f'admin:{topic.id}')])
    title = 'Pending applications' if kind == 'pending' else f'{kind.title()} sellers'
    send(uid, f'{title} · {topic.name}' if vendors else f'No {title.lower()} · {topic.name}',
         rows, authorization=(topic, 'view_applications'))


def configure_from_command(uid, chat_id, thread_id, name=None):
    if not bst.can_manage(uid, str(chat_id)):
        raise bst.BSTError('Only group admins and linked GTM admins can configure BST.')
    try:
        thread_id = int(thread_id)
    except (TypeError, ValueError):
        raise bst.BSTError('Run /bstadmin in a group, or DM /bstadmin <group_chat_id> <topic_id>.') from None
    topic = BSTTopic.query.filter_by(chat_id=str(chat_id), thread_id=int(thread_id)).first()
    if topic is None:
        topic = bst.save_topic(chat_id, thread_id, name or f'BST {chat_id} / {thread_id}', {}, False, uid=uid)
    return topic


SETTINGS = (
    ('pool', 'Cooldown pools and assignments', 'cooldowns'),
    ('benefits', 'Rank benefits for this pool', 'rank_benefits'),
    ('levels', 'Reputation levels', 'reputation'),
    ('tags', 'Native member tags', 'tags'),
    ('directory', 'Seller directory visibility', 'directory'),
    ('leaderboard', 'Leaderboard visibility', 'leaderboard'),
    ('visibility', 'Public strike visibility', 'visibility'),
    ('strikepolicy', 'Strike escalation policy', 'strike'),
    ('questions', 'Application questions', 'applications'),
    ('apprules', 'Application rules acknowledgment', 'applications'),
    ('appverify', 'Application email verification', 'applications'),
)


def setup_card(uid, topic):
    bst.require_manager(topic, uid, permission='manage_topics')
    try:
        bst.check_bot_permissions(topic.chat_id)
        diagnostic = 'The bot has Delete Messages permission.'
        rows = [] if topic.enabled else [[button('Confirm activation', f'activate:{topic.id}:{topic.version}')]]
    except bst.BSTError as exc:
        diagnostic = str(exc)
        rows = []
    pool = db.session.get(BSTCooldownPool, topic.cooldown_pool_id) if topic.cooldown_pool_id else None
    rows.extend([[button('Edit listing rules', f'config:{topic.id}')],
                 [button('Advanced settings', f'admin:{topic.id}'), button('Communities', 'admins')]])
    send(uid, f'Setup review · {topic.name}\n{diagnostic}\nApproval mode: {topic.group.approval_mode}'
         f'\nCooldown pool: {pool.name if pool else "None"}\n'
         f'Enforcement: {"Active" if topic.enabled else "Saved as a draft"}', rows)


SETTING_INPUT = {
    'pool': 'Enter a pool ID to assign it, 0 to clear it, name | minutes | listings to create a pool, '
            'or ID | name | minutes | listings to edit a shared pool.',
    'benefits': 'Enter one benefit per line as threshold | listings | minutes. Enter clear to remove benefits.',
    'levels': 'Enter one level per line as threshold | name | emoji | Telegram tag.',
    'strikepolicy': 'Enter expiry days | strike threshold | suspension hours. Use 0 for no expiration or no escalation.',
    'questions': 'Enter one question per line as key | required or optional | label. Include vendor_name as required.',
    'apprules': 'Enter the group rules to acknowledge, or type clear.',
    'appverify': 'Enter on to require verification for applications, or off to keep verification specific to each location.',
}


def cooldown_input(value: str) -> tuple[int, str, int | None, int | None]:
    if value.isascii() and value.isdecimal():
        return int(value), '', None, None
    fields = value.split('|')
    if len(fields) not in {3, 4}:
        raise bst.BSTError(SETTING_INPUT['pool'])
    pool_id = int(fields.pop(0)) if len(fields) == 4 else 0
    name, minutes, allowance = fields
    return pool_id, name, int(minutes), int(allowance)


def save_admin_setting(topic, key, value, uid, *, preview_token=None):
    if key == 'pool':
        cooldowns.configure(topic, *cooldown_input(value), uid=uid, expected=preview_token)
    elif key == 'benefits':
        cooldowns.configure_rank_benefits(topic, '' if value == 'clear' else value, uid=uid)
    elif key == 'levels':
        rep.configure(topic, value, topic.group.sync_tags, daily_limit=topic.group.vouch_daily_limit,
                      gap_minutes=topic.group.vouch_gap_minutes, uid=uid)
    elif key == 'strikepolicy':
        seller_moderation.configure_strikes(topic, *map(int, value.split('|')), uid=uid)
    elif key in {'questions', 'apprules', 'appverify'}:
        config = applications.definition(topic.group)
        questions = '\n'.join(f'{field} | {"required" if required else "optional"} | {label}'
                              for field, label, required in config['questions'])
        if key == 'appverify' and value not in {'on', 'off'}:
            raise bst.BSTError('Enter on or off.')
        applications.configure(topic, value if key == 'questions' else questions,
                               ('' if value == 'clear' else value) if key == 'apprules' else config['rules'],
                               value == 'on' if key == 'appverify' else config['verify_email'],
                               topic.group.application_revision, uid=uid)


def vouch_card(uid, vendor):
    row = db.session.get(BSTVouch, (vendor.id, uid))
    if row and row.state == 'active':
        action = 'withdraw'
        prompt = 'Withdraw your vouch for this seller?'
    else:
        rep.require_vouch_eligibility(vendor, uid)
        if row and row.state == 'invalidated':
            raise bst.BSTError('An administrator invalidated your vouch for this seller.')
        action = 'add'
        prompt = 'Confirm that you are vouching from firsthand experience. Reputation cannot guarantee future transactions.'
    seller_name = vendor.approved.get('vendor_name') or vendor.telegram_user_id
    send(uid, f'{seller_name} · {vendor.topic.name}\n{prompt}',
         [[button('Confirm ' + ('withdrawal' if action == 'withdraw' else 'vouch'),
                   f'vouch:{vendor.id}:{action}:{row.version if row else 0}')]])


def marketplace(uid, topic):
    rep.require_membership(topic.group, uid)
    vendor = bst.group_vendors(topic).filter_by(telegram_user_id=str(uid)).first()
    rows = [[button('My application', f'self:{vendor.id}'), button('My Posting Cooldowns', f'cooldowns:{vendor.id}:0')]] if vendor else []
    if topic.group.show_directory:
        rows.extend([[button('Seller directory', f'marketlist:{topic.id}:directory:0')],
                     [button('Newest sellers', f'marketlist:{topic.id}:newest:0')],
                     [button('Search sellers', f'marketsearch:{topic.id}'), button('Filter sellers', f'marketfilter:{topic.id}')]])
    if topic.group.show_leaderboard:
        rows.append([button('Reputation leaderboard', f'marketlist:{topic.id}:leaderboard:0')])
    if (topic.group.show_directory or topic.group.show_leaderboard) and (
            website := public_url('bst.marketplace', fallback=False, code=topic.code)):
        rows.append([{'text': 'Open marketplace on the web', 'url': website}])
    rows.append([button('Communities', 'communities'), button('Home', 'home')])
    send(uid, f'Marketplace Center · {topic.name}', rows)


def report_prompt(uid, vendor):
    if uid == vendor.telegram_user_id or not vendor.approved:
        raise bst.BSTError('This seller cannot be reported from this screen.')
    rep.require_membership(vendor.group, uid)
    bst.conversation(uid, {'mode': 'report_category', 'vendor_id': vendor.id})
    send(uid, 'Choose a private report category.', [
        [button(category.title(), f'reportcat:{vendor.id}:{category}')]
        for category in sorted(seller_moderation.REPORT_CATEGORIES)
    ] + [[button('Cancel', 'home')]])


def market_topic(topic_id):
    topic = db.session.get(BSTTopic, int(topic_id))
    if not topic or not topic.enabled:
        raise bst.BSTError('This marketplace is unavailable.')
    return topic


def market_list(uid, topic, view, page, search='', *, filter_key=''):
    if not 0 <= page <= 10000:
        raise bst.BSTError('This marketplace page is unavailable.')
    rank = int(filter_key[1:]) if filter_key.startswith('r') else None
    sellers = rep.marketplace_sellers(topic, uid, view, page, search, rank_threshold=rank,
                                      available_here=filter_key == 'here')
    suffix = f':{filter_key}' if filter_key else ''
    rows = []
    for number, (seller, count) in enumerate(sellers[:8], start=1 + page * 8):
        _, rank, emoji, _ = rep.current_level(seller, count)
        name = seller.approved.get('vendor_name') or 'Seller'
        label = f'{number}. ' if view == 'leaderboard' else ''
        rows.append([button(f'{label}{name} · {emoji} {rank} · {count}', f'marketprofile:{topic.id}:{seller.id}')])
    navigation = []
    if page > 0:
        navigation.append(button('Previous', f'marketlist:{topic.id}:{view}:{page - 1}{suffix}'))
    if len(sellers) > 8:
        navigation.append(button('Next', f'marketlist:{topic.id}:{view}:{page + 1}{suffix}'))
    if navigation:
        rows.append(navigation)
    rows.append([button('Marketplace', f'market:{topic.id}')])
    send(uid, f'Marketplace · {topic.name}' if sellers else 'No sellers match this view.', rows)


def handle_message(message, command, args):
    chat = message.get('chat') or {}
    uid = str((message.get('from') or {}).get('id') or '')
    private = chat.get('type') == 'private'
    if not uid or message.get('sender_chat') or (message.get('from') or {}).get('is_bot'):
        return False
    if private and command == '/reports':
        rows = BSTSellerReport.query.filter_by(reporter_id=uid, state='waiting_for_member').order_by(
            BSTSellerReport.id.desc()).limit(20).all()
        send(uid, 'Private reports awaiting your response.', [
            [button(f'Report {row.id}', f'reportreply:{row.id}')] for row in rows
        ] + [[button('Home', 'home')]])
        return True
    if private and command == '/start' and args.startswith('bsr_'):
        try:
            state = bst.conversation(uid)
            if state.get('mode') != 'report_recovery' or not secrets.compare_digest(state.get('token', ''), args[4:]):
                raise bst.BSTError('This private continuation is unavailable or expired.')
            vendor = db.session.get(BSTVendor, state['vendor_id'])
            if not vendor:
                raise bst.BSTError('This seller is no longer available.')
            report_prompt(uid, vendor)
        except bst.BSTError as exc:
            send(uid, str(exc))
        return True
    if command == '/cooldown' or (private and command == '/start' and args.startswith('bsc_')):
        try:
            if private and command == '/cooldown':
                vendors = BSTVendor.query.filter_by(telegram_user_id=uid).order_by(BSTVendor.id).limit(25).all()
                send(uid, 'My Posting Cooldowns', [
                    [button(vendor.topic.name, f'cooldowns:{vendor.id}:0')] for vendor in vendors
                ] or [[button('My applications', 'home')]])
            else:
                topic = (BSTTopic.query.filter_by(code=args[4:], enabled=True).first()
                         if private else bst.topic_for_message(message, enabled=True))
                if private:
                    if not topic:
                        raise bst.BSTError('This cooldown link has expired. Open /cooldown to choose a community.')
                    rep.require_membership(topic.group, uid)
                    vendor = bst.group_vendors(topic).filter_by(telegram_user_id=uid).first()
                    send(uid, f'{topic.name}\n{cooldowns.describe_eligibility(topic, vendor)}',
                         [[button('My Posting Cooldowns', f'cooldowns:{vendor.id}:0')]] if vendor else None)
                elif topic and (link := bst.start_link(topic, 'bsc')):
                    send_telegram_interactive_message(topic.chat_id, 'Check your posting cooldown privately.',
                                                      message_thread_id=bst.outgoing_thread(topic),
                                                      reply_markup={'inline_keyboard': [[{'text': 'Posting Cooldowns', 'url': link}]]},
                                                      continuation={'kind': 'plain'})
        except bst.BSTError as exc:
            db.session.rollback()
            send(uid, str(exc))
        return True
    if command in {'/vouch', '/report'} and not private:
        topic = bst.topic_for_message(message, enabled=True)
        if topic is None:
            return False
        reply = message.get('reply_to_message') or {}
        seller_id = str((reply.get('from') or {}).get('id') or '')
        seller = None if reply.get('sender_chat') or seller_id == uid else bst.group_vendors(topic).filter_by(
            telegram_user_id=seller_id).first()
        username = str(bst._get_config('telegram_bot_username') or '').strip().lstrip('@')
        if seller and username and (seller.approved if command == '/report' else seller.is_approved):
            prefix = 'bsp' if command == '/report' else 'bsv'
            url = f'https://t.me/{username}?start={prefix}_{topic.code}_{seller.id}'
            text = 'Continue privately with the marketplace bot.'
            markup = {'inline_keyboard': [[{'text': 'Open marketplace bot', 'url': url}]]}
        else:
            text = 'Reply to a different seller’s message to continue.'
            markup = None
        if command == '/report':
            result = delete_telegram_message_outcome(topic.chat_id, message.get('message_id'))
            if result.deferred or result.uncertain:
                from .telegram_interactions import queue_message_cleanup
                queue_message_cleanup(topic.chat_id, message.get('message_id'), outcome=result)
            payload = {'chat_id': uid, 'text': text}
            if markup:
                payload['reply_markup'] = markup
            ok, response = _telegram_api_post('sendMessage', payload, personal=True, require_private_interaction=True)
            if seller and seller.approved and username and not ok and response.get('error') == 'destination_not_started':
                token = secrets.token_urlsafe(20)
                bst.conversation(uid, {'mode': 'report_recovery', 'token': token, 'vendor_id': seller.id})
                sent = send_telegram_interactive_message(
                    topic.chat_id, 'Open the marketplace bot to continue privately.',
                    message_thread_id=bst.outgoing_thread(topic),
                    reply_markup={'inline_keyboard': [[{'text': 'Continue privately', 'url': f'https://t.me/{username}?start=bsr_{token}'}]]},
                    continuation={'kind': 'bst_command_reminder', 'topic': topic.id, 'chat': topic.chat_id,
                                  'thread': topic.thread_id, 'user': uid},
                )
                if sent:
                    from .bst_moderation import remember
                    remember(topic, sent, uid, 'reminder', due=datetime.utcnow() + timedelta(seconds=60))
            return True
        send_telegram_interactive_message(str(chat['id']), text, message_thread_id=bst.outgoing_thread(topic),
                                          reply_markup=markup, continuation={'kind': 'plain'})
        return True
    if private and command == '/start' and args.startswith('bsm_'):
        try:
            topic = BSTTopic.query.filter_by(code=args[4:]).first()
            bst.conversation(uid, {})
            marketplace(uid, market_topic(topic.id if topic else 0))
        except bst.BSTError as exc:
            db.session.rollback()
            send(uid, str(exc))
        return True
    if private and command == '/start' and args.startswith(('bsv_', 'bsp_')):
        try:
            code, vendor_id = args[4:].rsplit('_', 1)
            topic = BSTTopic.query.filter_by(code=code, enabled=True).first()
            vendor = db.session.get(BSTVendor, int(vendor_id))
            if not topic or not vendor or topic.group_id != vendor.group_id:
                raise bst.BSTError('This vouch link is unavailable.')
            bst.conversation(uid, {})
            if args.startswith('bsp_'):
                report_prompt(uid, vendor)
            else:
                vouch_card(uid, vendor)
        except (bst.BSTError, ValueError) as exc:
            db.session.rollback()
            send(uid, str(exc))
        return True
    if private and command == '/start' and args.startswith(('bsrview_', 'bsrqueue_', 'bsrself_')):
        if str(chat.get('id')) != uid:
            return True
        try:
            prefix, raw_id = args.split('_', 1)
            record_id = int(raw_id)
            bst.conversation(uid, {})
            if prefix == 'bsrself':
                applicant_card(uid, own_vendor(uid, record_id))
            elif prefix == 'bsrview':
                vendor = db.session.get(BSTVendor, record_id)
                if vendor is None:
                    raise bst.BSTError('This application is unavailable.')
                bst.require_manager(vendor.topic, uid)
                admin_vendor_card(uid, vendor, 0)
            else:
                topic = admin_topic(uid, record_id, 'view_applications')
                vendor_list(uid, topic, 'pending', 0)
        except (bst.BSTError, ValueError) as exc:
            db.session.rollback()
            send(uid, str(exc))
        return True
    if private and command in {'/start', '/help'} and not args and BSTTopic.query.filter_by(enabled=True).first():
        if User.query.filter_by(telegram_user_id=uid).first() is None:
            rows = [[button('My BST applications', 'home')], [button('BST administration', 'admins')]]
            if profile_url := public_url('main.profile', anchor='telegram-link'):
                rows.append([{'text': 'Open GTM Profile', 'url': profile_url}])
            send(uid, 'For BST, use your group’s Apply to Sell button to apply, or /bst to view your applications. '
                 'BST applicants do not need a GTM account. Group admins can use /bstadmin. '
                 'To use GTM group-test features, open your GTM profile and select Generate Telegram Link.', rows)
            return True
    is_start = command == '/start' and args.startswith(('bst_', 'bsa_', 'bsz_'))
    if command in {'/bst', '/bstadmin', '/bstsetup'} or is_start:
        try:
            if not private:
                topic = bst.topic_for_message(message)
                if command in {'/bstadmin', '/bstsetup'} and (location := bst.message_location(message)):
                    topic = configure_from_command(uid, *location, f'{chat.get("title", "BST")} / {location[1]}')
                if topic is None:
                    return False
                if topic.enabled:
                    from .telegram_interactions import queue_message_cleanup
                    deletion = delete_telegram_message_outcome(str(chat['id']), message.get('message_id'))
                    if deletion.deferred or deletion.uncertain:
                        queue_message_cleanup(chat['id'], message.get('message_id'), outcome=deletion)
                link = bst.start_link(topic, 'bsz') if command == '/bstsetup' else bst.topic_link(topic, admin=command == '/bstadmin')
                if link:
                    label = {'/bstsetup': 'Resume Setup', '/bstadmin': 'B/S/T Admin'}.get(command, 'Apply to Sell / My Application')
                    links = [[{'text': label, 'url': link}]]
                    if command == '/bst':
                        links.append([{'text': 'Marketplace', 'url': link.rsplit('=', 1)[0] + '=bsm_' + topic.code}])
                    sent = send_telegram_interactive_message(str(chat['id']), 'Continue privately in the B/S/T bot.',
                        message_thread_id=bst.outgoing_thread(topic), reply_markup={'inline_keyboard': links},
                        continuation={'kind': 'bst_command_reminder', 'topic': topic.id, 'chat': str(chat['id']),
                                      'thread': topic.thread_id, 'user': uid})
                    if sent:
                        from .bst_moderation import remember
                        remember(topic, sent, uid, 'reminder', due=datetime.utcnow() + timedelta(seconds=60))
                return True
            bst.conversation(uid, {})
            if is_start:
                prefix, code = args.split('_', 1)
                topic = BSTTopic.query.filter_by(code=code).first()
                if topic is None:
                    raise bst.BSTError('This BST application link is unavailable. Ask a group admin for the current link.')
                if prefix == 'bsz':
                    setup_card(uid, topic)
                elif prefix == 'bsa':
                    admin_card(uid, topic)
                else:
                    if not topic.enabled:
                        raise bst.BSTError('This BST topic is currently disabled.')
                    rep.require_membership(topic.group, uid)
                    vendor = bst.get_vendor(topic, uid, (message.get('from') or {}).get('username'))
                    if vendor.status == 'draft' and vendor.group.approval_mode == 'formal':
                        next_field(uid, vendor)
                    else:
                        applicant_card(uid, vendor)
            elif command in {'/bstadmin', '/bstsetup'}:
                if args:
                    parts = args.split()
                    if len(parts) != 2:
                        raise bst.BSTError(f'Use {command} <group_chat_id> <topic_id>.')
                    topic = configure_from_command(uid, parts[0], parts[1])
                    (setup_card if command == '/bstsetup' else admin_card)(uid, topic)
                else:
                    admin_home(uid)
            else:
                home(uid)
        except (bst.BSTError, ValueError, TypeError) as exc:
            db.session.rollback()
            if private:
                send(uid, str(exc))
            elif command in {'/bstadmin', '/bstsetup'} and bst.can_manage(uid, str(chat.get('id'))):
                send_telegram_interactive_message(str(chat.get('id')), str(exc),
                                                  message_thread_id=message.get('message_thread_id'),
                                                  continuation={'kind': 'plain'})
        return True
    if not private or command:
        return False
    state = bst.conversation(uid)
    if not state:
        return False
    replied_id = (message.get('reply_to_message') or {}).get('message_id')
    if replied_id and str(replied_id) != state.get('prompt_message_id'):
        return False
    text = message.get('text') or ''
    menu_context = _menu_message.set(state.get('prompt_message_id') if state.get('mode') in {
        'field', 'email_code', 'review_reason',
    } else None)
    try:
        mode = state.get('mode')
        if mode == 'field':
            vendor = own_vendor(uid, state['vendor_id'])
            bst.save_answer(vendor, state['field'], text, state['version'])
            if state.get('guided') and vendor.group.approval_mode == 'formal':
                next_field(uid, vendor)
            else:
                bst.conversation(uid, {})
                applicant_card(uid, vendor)
        elif mode == 'email_code':
            vendor = own_vendor(uid, state['vendor_id'])
            bst.verify_email(vendor, text)
            bst.conversation(uid, {})
            applicant_card(uid, vendor, feedback='Email verified.')
        elif mode == 'review_reason':
            vendor = db.session.get(BSTVendor, state['vendor_id'])
            if vendor is None or vendor.status != 'pending' or vendor.version != state['version']:
                raise bst.BSTError('This application changed. Reopen it before reviewing.')
            bst.require_manager(vendor.topic, uid, permission=bst.DECISION_PERMISSIONS[state['action']])
            reason = text.strip()
            if not reason or len(reason) > 2000:
                raise bst.BSTError('Enter a reason between 1 and 2,000 characters.')
            state = dict(state, mode='review_confirmation', reason=reason, token=secrets.token_urlsafe(8))
            bst.conversation(uid, state)
            review_confirmation(uid, vendor, state)
        elif mode == 'decision':
            vendor = db.session.get(BSTVendor, state['vendor_id'])
            if vendor is None:
                raise bst.BSTError('Application not found.')
            hours = None
            if state['action'] == 'suspend' and '|' in text:
                raw_hours, text = text.split('|', 1)
                hours = int(raw_hours.strip())
            bst.decide(vendor, state['action'], state['version'], text, uid=uid,
                       suspension_hours=hours, suspension_id=state.get('suspension_id'))
            bst.conversation(uid, {})
            admin_vendor_card(uid, vendor)
        elif mode == 'rename':
            topic = admin_topic(uid, state['topic_id'], 'manage_topics')
            bst.save_topic(topic.chat_id, topic.thread_id, text, bst.options(topic), topic.enabled, topic, state['version'], uid=uid)
            bst.conversation(uid, {})
            config_card(uid, topic)
        elif mode == 'delegate':
            topic = admin_topic(uid, state['topic_id'], 'delegate')
            fields = text.split()
            if not fields:
                raise bst.BSTError('Enter a Telegram user ID to continue.')
            target, *permissions = fields
            bst.set_delegate(topic, target, permissions, uid=uid)
            bst.conversation(uid, {})
            send(uid, 'Group permissions saved.')
            admin_card(uid, topic)
        elif mode == 'admin_setting':
            key = state['key']
            permission = next((permission for name, _, permission in SETTINGS if name == key), '')
            topic = admin_topic(uid, state['topic_id'], permission)
            value = text.strip()
            if not value or len(value) > 1800:
                raise bst.BSTError('Enter a setting value of up to 1,800 characters.')
            confirm = f'savesetting:{topic.id}:{key}'
            summary = f'Apply these changes to {topic.name}?\n\n{value}'
            pending = dict(state, mode='confirm_setting', value=value)
            if key == 'pool':
                change = cooldowns.preview(topic, *cooldown_input(value), uid=uid)
                if len(change.summary) > 4000:
                    raise bst.BSTError('This change affects too many locations to preview in Telegram. Use web administration.')
                summary = 'Review cooldown change\n\n' + change.summary
                pending['preview_token'] = change.token
                confirm += ':' + change.token[:16]
            bst.conversation(uid, pending)
            send(uid, summary, [[button('Confirm', confirm), button('Cancel', f'admin:{topic.id}')]])
        elif mode == 'market_search':
            topic = market_topic(state['topic_id'])
            search = text.strip()[:80]
            bst.conversation(uid, {'mode': 'market_results', 'topic_id': topic.id, 'search': search})
            market_list(uid, topic, 'directory', 0, search)
        elif mode == 'public_description':
            vendor = own_vendor(uid, state['vendor_id'])
            rep.set_public_description(vendor, uid, text)
            bst.conversation(uid, {})
            applicant_card(uid, vendor)
        elif mode == 'seller_report':
            vendor = db.session.get(BSTVendor, state['vendor_id'])
            if not vendor:
                raise bst.BSTError('This seller is no longer available.')
            description = seller_moderation.reason_text(text)
            bst.conversation(uid, dict(state, mode='report_evidence', description=description))
            send(uid, 'Add a short evidence reference or type skip. Omit payment, shipping, and other sensitive details.',
                 [[button('Cancel', 'home')]])
        elif mode == 'report_evidence':
            vendor = db.session.get(BSTVendor, state['vendor_id'])
            if not vendor:
                raise bst.BSTError('This seller is no longer available.')
            evidence = None if text.strip().casefold() == 'skip' else seller_moderation.reason_text(text)
            token = secrets.token_urlsafe(12)
            bst.conversation(uid, dict(state, mode='confirm_report', evidence=evidence, token=token))
            summary = (f'Review your private report\nCategory: {state["category"].title()}\n\n{state["description"]}'
                       f'\n\nEvidence reference: {evidence or "None"}')
            send(uid, summary, [[button('Submit private report', f'reportconfirm:{token}'), button('Cancel', 'home')]])
        elif mode == 'report_reply':
            row = db.session.get(BSTSellerReport, state['report_id'])
            if not row:
                raise bst.BSTError('This report is unavailable.')
            seller_moderation.submit_information(row, uid, text)
            bst.conversation(uid, {})
            send(uid, 'Your private response was submitted.')
        elif mode in {'report_review', 'seller_discipline'}:
            vendor = db.session.get(BSTVendor, state['vendor_id'])
            if not vendor:
                raise bst.BSTError('This seller is unavailable.')
            if mode == 'report_review':
                if state['action'] == 'information':
                    seller_moderation.request_information(vendor, state['record_id'], text, uid=uid)
                else:
                    outcome, reason = text.split('|', 1)
                    seller_moderation.close_report(vendor, state['record_id'], reason, uid=uid, resolution=outcome.strip())
            elif state['action'] == 'remove':
                seller_moderation.discipline(vendor, 'remove', text, uid=uid, strike_id=state['record_id'])
            else:
                category, severity, expiry, reason = map(str.strip, text.split('|', 3))
                seller_moderation.discipline(vendor, state['action'], reason, uid=uid, category=category,
                                             severity=severity, expiry_days=int(expiry) if expiry else None)
            bst.conversation(uid, {})
            send(uid, 'Moderation record saved.', [[button('Administration', f'admin:{vendor.topic_id}')]])
        elif mode == 'strike_appeal':
            vendor = own_vendor(uid, state['vendor_id'])
            seller_moderation.appeal(vendor, state['record_id'], uid, text)
            bst.conversation(uid, {})
            send(uid, 'Your private strike appeal was submitted.', [[button('Home', 'home')]])
        elif mode in {'resolve_appeal', 'invalidate_vouch'}:
            vendor = db.session.get(BSTVendor, state['vendor_id'])
            if not vendor:
                raise bst.BSTError('This seller is unavailable.')
            if mode == 'resolve_appeal':
                seller_moderation.resolve_appeal(vendor, state['record_id'], state['accept'], text, uid=uid)
            else:
                rep.record_vouch(vendor, state['voucher_id'], 'invalidate', text,
                                 uid=uid, expected_version=state['version'])
            bst.conversation(uid, {})
            send(uid, 'Review saved.', [[button('Back', f'view:{vendor.id}')]])
        elif mode == 'seller_pool_adjustment':
            vendor = db.session.get(BSTVendor, state['vendor_id'])
            if not vendor:
                raise bst.BSTError('This seller is unavailable.')
            action, fields = map(str.strip, text.split('|', 1))
            allowance = minutes = hours = None
            if action == 'override':
                listings, window, duration, fields = map(str.strip, fields.split('|', 3))
                allowance, minutes, hours = int(listings), int(window), int(duration)
            cooldowns.change_seller_allowance(vendor, state['pool_id'], action, fields, allowance, minutes, hours, uid=uid)
            bst.conversation(uid, {})
            send(uid, 'Seller cooldown adjustment saved.', [[button('Back', f'sellerpools:{vendor.id}')]])
        elif mode == 'create':
            topic = admin_topic(uid, state['topic_id'], 'preapprove')
            data = dict(state.get('data') or {})
            field = state['field']
            labels = applications.questions(topic.group)
            data[field] = bst.telegram_id(text) if field == 'telegram_user_id' else bst.validate_answer(field, text, labels)
            required = [key for key, _, required in applications.definition(topic.group)['questions'] if required]
            fields = ['telegram_user_id', *required] if topic.group.approval_mode == 'formal' else ['telegram_user_id']
            following = next((key for key in fields if key not in data), None)
            if following:
                state.update(data=data, field=following)
                bst.conversation(uid, state)
                send(uid, 'Enter ' + labels.get(following, 'numeric Telegram user ID') + ':', [[button('Cancel', f'admin:{topic.id}')]])
            else:
                state.update(data=data, mode='create_preview')
                bst.conversation(uid, state)
                summary = '\n'.join(f'{labels.get(key, "Telegram ID")}: {value}' for key, value in data.items())
                send(uid, f'Create and approve vendor for {topic.name}?\n{summary}\n'
                     + ('Email verification will still be required before posting.' if bst.options(topic)['verify_email'] else ''),
                     [[button('Create and approve', f'preapprove:{topic.id}')], [button('Cancel', f'admin:{topic.id}')]])
        else:
            return False
    except (bst.BSTError, ValueError, TypeError) as exc:
        db.session.rollback()
        if state.get('mode') in {'field', 'email_code', 'review_reason'} and state.get('prompt_message_id'):
            cancel = f"view:{state['vendor_id']}:{state.get('queue_page', -1)}" if state['mode'] == 'review_reason' else f"self:{state['vendor_id']}"
            send(uid, f'{exc}\nReply to try again or go back.', [[button('Back', cancel)]], reuse_prompt=True)
        else:
            send(uid, str(exc) + '\nUse /bst or /bstadmin to return to the menu.')
    finally:
        _menu_message.reset(menu_context)
    return True


def handle_callback(query):
    message = query.get('message') or {}
    chat = message.get('chat') or {}
    uid = str((query.get('from') or {}).get('id') or '')
    action = str(query.get('data') or '').split(':', 2)
    navigational = {'marketlist', 'marketprofile', 'locations', 'cooldetail', 'rephistory', 'communities',
                    'self', 'home', 'continue', 'fields', 'answers', 'approvedanswers', 'edit', 'apprules',
                    'appack', 'submit', 'verify', 'withdraw', 'withdrawconfirm', 'posting', 'sellertools',
                    'admin', 'list', 'view', 'details', 'decide', 'reviewconfirm', 'reviewfield', 'sellermanage',
                    'reviewalerts', 'alertmode', 'alertreminder', 'nextreview'}
    edit = (chat.get('type') == 'private' and str(chat.get('id')) == uid and len(action) >= 2
            and action[1] in navigational)
    token = _menu_message.set(message.get('message_id') if edit else None)
    try:
        return _handle_callback(query)
    finally:
        _menu_message.reset(token)


def _handle_callback(query):
    uid = str((query.get('from') or {}).get('id') or '')
    chat = (query.get('message') or {}).get('chat') or {}
    if not uid or chat.get('type') != 'private' or str(chat.get('id')) != uid:
        return 'Open /bst or /bstadmin in a private chat with the bot.'
    parts = str(query.get('data') or '').split(':')[1:]
    try:
        action = parts[0]
        if action in {'home', 'admins', 'self', 'admin', 'config', 'list', 'view', 'details', 'answers', 'approvedanswers', 'link', 'sellermanage', 'nextreview', 'fields', 'posting', 'sellertools'}:
            bst.conversation(uid, {})
        if action == 'communities':
            bst.conversation(uid, {})
            rows = []
            owned = db.session.query(BSTVendor.group_id).filter_by(telegram_user_id=uid)
            observed = db.session.query(BSTMembershipObservation.group_id).filter_by(
                telegram_user_id=uid).filter(BSTMembershipObservation.active_since.is_not(None))
            candidates = owned.statement.union(observed.statement).subquery()
            for group_id, in db.session.query(candidates.c.group_id).order_by(candidates.c.group_id).limit(16):
                topic = BSTTopic.query.filter_by(group_id=group_id, enabled=True).order_by(BSTTopic.id).first()
                if topic:
                    try:
                        rep.require_membership(topic.group, uid)
                    except bst.BSTError:
                        continue
                    rows.append([button(topic.name, f'market:{topic.id}')])
            rows.append([button('Home', 'home')])
            send(uid, 'My Communities\nOpen /bst inside a selling location to join its Marketplace Center.', rows)
        elif action == 'rephistory':
            vendor = own_vendor(uid, parts[1])
            rep.require_membership(vendor.group, uid)
            page = max(0, min(1000, int(parts[2])))
            events = BSTEvent.query.filter(BSTEvent.vendor_id == vendor.id, BSTEvent.action.in_(
                ['vouch_add', 'vouch_withdraw', 'vouch_invalidate'])).order_by(
                    BSTEvent.id.desc()).offset(page * 10).limit(11).all()
            labels = {'vouch_add': 'Vouch added', 'vouch_withdraw': 'Vouch withdrawn', 'vouch_invalidate': 'Vouch invalidated'}
            lines = [f'{event.created_at:%Y-%m-%d} · {labels[event.action]}' for event in events[:10]]
            rows = [[button('Back', f'self:{vendor.id}'), button('Home', 'home')]]
            if page:
                rows.append([button('Previous', f'rephistory:{vendor.id}:{page - 1}')])
            if len(events) > 10:
                rows.append([button('Next', f'rephistory:{vendor.id}:{page + 1}')])
            send(uid, '\n'.join(['Reputation history'] + (lines or ['No reputation events yet.'])), rows)
        elif action == 'cooldowns':
            vendor = own_vendor(uid, parts[1])
            rep.require_membership(vendor.group, uid)
            page = max(0, min(1000, int(parts[2])))
            topics = BSTTopic.query.filter_by(group_id=vendor.group_id, enabled=True).order_by(
                BSTTopic.name, BSTTopic.id).offset(page * 8).limit(9).all()
            rows = [[button(topic.name, f'cooldetail:{vendor.id}:{topic.id}:{page}')] for topic in topics[:8]]
            if page:
                rows.append([button('Previous', f'cooldowns:{vendor.id}:{page - 1}')])
            if len(topics) > 8:
                rows.append([button('Next', f'cooldowns:{vendor.id}:{page + 1}')])
            rows.append([button('Back to my application', f'self:{vendor.id}'), button('Home', 'home')])
            send(uid, 'My Posting Cooldowns\nChoose a selling location.' if topics else
                 'My Posting Cooldowns\nThis community has no enabled selling locations.', rows)
        elif action == 'cooldetail':
            vendor = own_vendor(uid, parts[1])
            topic = BSTTopic.query.filter_by(id=int(parts[2]), group_id=vendor.group_id, enabled=True).first()
            if not topic:
                raise bst.BSTError('This selling location is no longer available.')
            rep.require_membership(vendor.group, uid)
            send(uid, f'{topic.name}\n{cooldowns.describe_eligibility(topic, vendor)}',
                 [[button('Back', f'cooldowns:{vendor.id}:{int(parts[3])}'), button('Home', 'home')]])
        elif action == 'reportcat':
            vendor = db.session.get(BSTVendor, int(parts[1]))
            state = bst.conversation(uid)
            if (not vendor or state.get('mode') != 'report_category' or state.get('vendor_id') != vendor.id
                    or parts[2] not in seller_moderation.REPORT_CATEGORIES):
                raise bst.BSTError('This private report prompt has expired.')
            rep.require_membership(vendor.group, uid)
            bst.conversation(uid, {'mode': 'seller_report', 'vendor_id': vendor.id, 'category': parts[2]})
            send(uid, 'Describe the concern privately in up to 1,500 characters.', [[button('Cancel', 'home')]])
        elif action == 'reportconfirm':
            state = bst.conversation(uid)
            if state.get('mode') != 'confirm_report' or not secrets.compare_digest(state.get('token', ''), parts[1]):
                raise bst.BSTError('This private report preview has expired.')
            vendor = db.session.get(BSTVendor, state['vendor_id'])
            if not vendor:
                raise bst.BSTError('This seller is no longer available.')
            seller_moderation.report(vendor, uid, state['description'], category=state['category'],
                                     evidence=state['evidence'])
            bst.conversation(uid, {})
            send(uid, 'Your private report was submitted to marketplace administrators.')
        elif action == 'reportreply':
            row = BSTSellerReport.query.filter_by(id=int(parts[1]), reporter_id=uid, state='waiting_for_member').first()
            if not row:
                raise bst.BSTError('This report is not waiting for your response.')
            vendor = db.session.get(BSTVendor, row.vendor_id)
            rep.require_membership(vendor.group, uid)
            bst.conversation(uid, {'mode': 'report_reply', 'report_id': row.id})
            send(uid, f'Report {row.id}\n{row.information_request}', [[button('Cancel', 'home')]])
        elif action == 'reports':
            topic = admin_topic(uid, parts[1], 'reports')
            page = max(0, min(1000, int(parts[2])))
            records = BSTSellerReport.query.join(BSTVendor).filter(
                BSTVendor.group_id == topic.group_id).order_by(
                    BSTSellerReport.closed_at.is_not(None), BSTSellerReport.id.desc()).offset(page * 8).limit(9).all()
            rows = [[button(f'#{row.id} · {row.category} · {row.state}', f'reportview:{topic.id}:{row.id}')] for row in records[:8]]
            if page:
                rows.append([button('Previous', f'reports:{topic.id}:{page - 1}{suffix}')])
            if len(records) > 8:
                rows.append([button('Next', f'reports:{topic.id}:{page + 1}{suffix}')])
            rows.append([button('All reports', f'reports:{topic.id}:0') if open_only
                         else button('Open reports', f'reports:{topic.id}:0:open')])
            rows.append([button('Back', f'admin:{topic.id}')])
            send(uid, 'Open private reports' if open_only else 'Private reports', rows, authorization=(topic, 'reports'))
        elif action in {'reportview', 'reportaction'}:
            topic = admin_topic(uid, parts[1], 'reports')
            row = BSTSellerReport.query.join(BSTVendor).filter(
                BSTSellerReport.id == int(parts[2]), BSTVendor.group_id == topic.group_id).first()
            if not row:
                raise bst.BSTError('This report is unavailable.')
            if action == 'reportaction':
                if row.closed_at or parts[3] not in {'information', 'resolve'}:
                    raise bst.BSTError('This report action is no longer available.')
                bst.conversation(uid, {'mode': 'report_review', 'record_id': row.id, 'vendor_id': row.vendor_id,
                                       'action': parts[3]})
                prompt = ('Enter the question to send privately.' if parts[3] == 'information' else
                          'Enter outcome | reason. Outcomes: ' + ', '.join(sorted(seller_moderation.RESOLUTIONS)))
                send(uid, prompt, [[button('Cancel', f'reportview:{topic.id}:{row.id}')]])
            else:
                bst.conversation(uid, {})
                body = f'Private report #{row.id} · {row.category} · {row.state}\n{row.description}'
                if row.evidence:
                    body += f'\nEvidence reference: {row.evidence}'
                if row.information_response:
                    body += f'\nReporter response: {row.information_response}'
                rows = [] if row.closed_at else [[button('Request information', f'reportaction:{topic.id}:{row.id}:information'),
                                                 button('Resolve', f'reportaction:{topic.id}:{row.id}:resolve')]]
                rows.append([button('Back', f'reports:{topic.id}:0')])
                send(uid, body, rows, authorization=(topic, 'reports'))
        elif action in {'sellerpools', 'sellerpool'}:
            vendor = db.session.get(BSTVendor, int(parts[1]))
            if not vendor:
                raise bst.BSTError('This seller is unavailable.')
            bst.require_manager(vendor.topic, uid, permission='reset_cooldowns')
            if action == 'sellerpools':
                pools = BSTCooldownPool.query.filter_by(group_id=vendor.group_id).order_by(
                    BSTCooldownPool.name).limit(20).all()
                rows = [[button(pool.name, f'sellerpool:{vendor.id}:{pool.id}')] for pool in pools]
                rows.append([button('Back', f'view:{vendor.id}')])
                send(uid, 'Choose the pool to adjust.', rows)
            else:
                pool = BSTCooldownPool.query.filter_by(id=int(parts[2]), group_id=vendor.group_id).first()
                if not pool:
                    raise bst.BSTError('This pool is unavailable.')
                bst.conversation(uid, {'mode': 'seller_pool_adjustment', 'vendor_id': vendor.id, 'pool_id': pool.id})
                send(uid, f'{pool.name}\nEnter reset | reason, clear | reason, '
                     'or override | listings | interval minutes | duration hours | reason.',
                     [[button('Cancel', f'sellerpools:{vendor.id}')]])
        elif action in {'mystrikes', 'appealstrike'}:
            vendor = own_vendor(uid, parts[1])
            rep.require_membership(vendor.group, uid)
            active = seller_moderation.active_strikes(vendor)
            if action == 'appealstrike':
                row = active.filter(BSTSellerStrike.id == int(parts[2])).first()
                if not row:
                    raise bst.BSTError('This strike is no longer active.')
                bst.conversation(uid, {'mode': 'strike_appeal', 'vendor_id': vendor.id, 'record_id': row.id})
                send(uid, f'{row.category.title()} strike #{row.id}\n{row.reason}\n\nEnter the reason for your appeal.',
                     [[button('Cancel', f'self:{vendor.id}')]])
            else:
                page = max(0, min(1000, int(parts[2])))
                records = active.order_by(BSTSellerStrike.id.desc()).offset(page * 8).limit(9).all()
                rows = [[button(f'Appeal #{row.id} · {row.category}', f'appealstrike:{vendor.id}:{row.id}')] for row in records[:8]]
                if page:
                    rows.append([button('Previous', f'mystrikes:{vendor.id}:{page - 1}')])
                if len(records) > 8:
                    rows.append([button('Next', f'mystrikes:{vendor.id}:{page + 1}')])
                rows.append([button('Back', f'self:{vendor.id}')])
                send(uid, 'My active strikes', rows)
        elif action in {'appeals', 'appealview', 'appealdecision', 'vouchadmin', 'invalidatevouch'}:
            vendor = db.session.get(BSTVendor, int(parts[1]))
            if not vendor:
                raise bst.BSTError('This seller is unavailable.')
            if action in {'vouchadmin', 'invalidatevouch'}:
                bst.require_manager(vendor.topic, uid, permission='vouches')
                if action == 'vouchadmin':
                    page = max(0, min(1000, int(parts[2])))
                    reciprocal, recent = rep.review_indicators(vendor)
                    records = BSTVouch.query.filter_by(vendor_id=vendor.id, state='active').order_by(
                        BSTVouch.voucher_id).offset(page * 8).limit(9).all()
                    rows = [[button(f'Review voucher {row.voucher_id}', f'invalidatevouch:{vendor.id}:{row.voucher_id}:{row.version}')]
                            for row in records[:8]]
                    if page:
                        rows.append([button('Previous', f'vouchadmin:{vendor.id}:{page - 1}')])
                    if len(records) > 8:
                        rows.append([button('Next', f'vouchadmin:{vendor.id}:{page + 1}')])
                    rows.append([button('Back', f'view:{vendor.id}')])
                    send(uid, f'Private vouch review\nReciprocal active vouches: {reciprocal}\nVouches issued in the last 24h: {recent}', rows)
                else:
                    row = db.session.get(BSTVouch, (vendor.id, parts[2]))
                    if not row or row.state != 'active' or row.version != int(parts[3]):
                        raise bst.BSTError('This vouch changed. Reopen the seller.')
                    bst.conversation(uid, {'mode': 'invalidate_vouch', 'vendor_id': vendor.id,
                                           'voucher_id': row.voucher_id, 'version': row.version})
                    send(uid, 'Enter the reason to invalidate this vouch.',
                         [[button('Cancel', f'vouchadmin:{vendor.id}:0')]])
            else:
                bst.require_manager(vendor.topic, uid, permission='reverse_strike')
                if action == 'appeals':
                    appeals = BSTEvent.query.filter_by(vendor_id=vendor.id, action='strike_appeal').order_by(
                        BSTEvent.id.desc()).limit(20).all()
                    send(uid, 'Private strike appeals', [[button(f'Appeal #{item.id}', f'appealview:{vendor.id}:{item.id}')]
                                                        for item in appeals] + [[button('Back', f'discipline:{vendor.id}:0')]])
                else:
                    item = BSTEvent.query.filter_by(id=int(parts[2]), vendor_id=vendor.id, action='strike_appeal').first()
                    if not item:
                        raise bst.BSTError('This appeal is unavailable.')
                    if action == 'appealview':
                        send(uid, item.details['reason'], [
                            [button('Accept', f'appealdecision:{vendor.id}:{item.id}:yes'),
                             button('Decline', f'appealdecision:{vendor.id}:{item.id}:no')],
                            [button('Back', f'appeals:{vendor.id}')],
                        ])
                    else:
                        if parts[3] not in {'yes', 'no'}:
                            raise bst.BSTError('This appeal decision is unavailable.')
                        bst.conversation(uid, {'mode': 'resolve_appeal', 'vendor_id': vendor.id,
                                               'record_id': item.id, 'accept': parts[3] == 'yes'})
                        send(uid, 'Enter the decision reason.', [[button('Cancel', f'appeals:{vendor.id}')]])
        elif action in {'discipline', 'disciplineaction', 'suspensions', 'liftsuspension', 'audit'}:
            vendor = db.session.get(BSTVendor, int(parts[1]))
            if not vendor:
                raise bst.BSTError('This seller is unavailable.')
            if action == 'audit':
                bst.require_manager(vendor.topic, uid, permission='audit')
                page = max(0, min(1000, int(parts[2])))
                records = BSTEvent.query.filter_by(vendor_id=vendor.id).order_by(
                    BSTEvent.id.desc()).offset(page * 10).limit(11).all()
                rows = [[button('Back', f'view:{vendor.id}')]]
                if page:
                    rows.append([button('Previous', f'audit:{vendor.id}:{page - 1}')])
                if len(records) > 10:
                    rows.append([button('Next', f'audit:{vendor.id}:{page + 1}')])
                send(uid, '\n'.join([f'Seller audit history'] + [
                    f'{record.created_at:%Y-%m-%d} · {record.action} · {record.details.get("authorization_source", "recorded")}'
                    for record in records[:10]
                ]), rows)
            elif action in {'suspensions', 'liftsuspension'}:
                bst.require_manager(vendor.topic, uid, permission='reinstate')
                if action == 'suspensions':
                    rows = [[button(f'Lift #{row.id} · {row.ends_at:%Y-%m-%d %H:%M} UTC' if row.ends_at else
                                    f'Lift #{row.id} · indefinite', f'liftsuspension:{vendor.id}:{row.id}:{vendor.version}')]
                            for row in bst.active_suspensions(vendor).limit(20)]
                    rows.append([button('Back', f'view:{vendor.id}')])
                    send(uid, 'Active suspensions', rows)
                else:
                    suspension_id, version = int(parts[2]), int(parts[3])
                    bst.conversation(uid, {'mode': 'decision', 'vendor_id': vendor.id, 'action': 'reinstate',
                                           'version': version, 'suspension_id': suspension_id})
                    send(uid, 'Enter the reason to lift this suspension.', [[button('Cancel', f'view:{vendor.id}')]])
            elif action == 'discipline':
                allowed = bst.management_permissions(uid, vendor.group.chat_id)
                if not allowed.intersection({'warning', 'strike', 'reverse_strike'}):
                    raise bst.BSTError('You do not have permission to manage strikes.')
                rows = [[button(f'Issue {kind}', f'disciplineaction:{vendor.id}:{kind}')]
                        for kind in ('warning', 'strike') if kind in allowed]
                page = max(0, min(1000, int(parts[2])))
                records = BSTSellerStrike.query.filter_by(vendor_id=vendor.id).order_by(
                    BSTSellerStrike.id.desc()).offset(page * 8).limit(9).all()
                if 'reverse_strike' in allowed:
                    rows.extend([[button(f'Reverse {row.kind} #{row.id}', f'disciplineaction:{vendor.id}:remove:{row.id}')]
                                 for row in records[:8] if not row.removed_at])
                    rows.append([button('Strike appeals', f'appeals:{vendor.id}')])
                if page:
                    rows.append([button('Previous', f'discipline:{vendor.id}:{page - 1}')])
                if len(records) > 8:
                    rows.append([button('Next', f'discipline:{vendor.id}:{page + 1}')])
                rows.append([button('Back', f'view:{vendor.id}')])
                send(uid, '\n'.join(['Warnings and strikes'] + [f'#{row.id} · {row.kind} · {row.category} · {row.severity}' for row in records[:8]]), rows)
            else:
                kind = parts[2]
                bst.require_manager(vendor.topic, uid, permission={'warning': 'warning', 'strike': 'strike',
                                                                   'remove': 'reverse_strike'}[kind])
                bst.conversation(uid, {'mode': 'seller_discipline', 'vendor_id': vendor.id,
                                       'action': kind, 'record_id': int(parts[3]) if kind == 'remove' else None})
                prompt = ('Enter a reversal reason.' if kind == 'remove' else
                          'Enter category | severity | expiry days | reason. Leave expiry blank for the group default. '
                          'Categories: ' + ', '.join(sorted(seller_moderation.STRIKE_CATEGORIES)) +
                          '. Severity: minor, standard, serious.')
                send(uid, prompt, [[button('Cancel', f'discipline:{vendor.id}:0')]])
        elif action == 'vouch':
            vendor = db.session.get(BSTVendor, int(parts[1]))
            if not vendor or parts[2] not in {'add', 'withdraw'}:
                raise bst.BSTError('This vouch link is unavailable.')
            rep.record_vouch(vendor, uid, parts[2], uid=uid, expected_version=int(parts[3]))
            send(uid, 'Vouch recorded.' if parts[2] == 'add' else 'Vouch withdrawn.')
        elif action == 'market':
            bst.conversation(uid, {})
            marketplace(uid, market_topic(parts[1]))
        elif action == 'marketlist':
            topic = market_topic(parts[1])
            state = bst.conversation(uid)
            search = state.get('search', '') if (state.get('mode') == 'market_results'
                                                   and state.get('topic_id') == topic.id and parts[2] == 'directory') else ''
            filter_key = parts[4] if len(parts) > 4 else ''
            market_list(uid, topic, parts[2], int(parts[3]), search if not filter_key else '', filter_key=filter_key)
        elif action == 'marketfilter':
            topic = market_topic(parts[1])
            rep.require_membership(topic.group, uid)
            if not topic.group.show_directory:
                raise bst.BSTError('The seller directory is disabled.')
            bst.conversation(uid, {})
            rows = [[button('Eligible in this location', f'marketlist:{topic.id}:directory:0:here')]]
            rows.extend([[button(label, f'marketlist:{topic.id}:directory:0:r{threshold}')]
                         for threshold, label, _, _ in rep.levels(topic.group)])
            rows.append([button('Back', f'market:{topic.id}')])
            send(uid, 'Filter the seller directory', rows)
        elif action == 'marketsearch':
            topic = market_topic(parts[1])
            rep.require_membership(topic.group, uid)
            if not topic.group.show_directory:
                raise bst.BSTError('The seller directory is disabled.')
            bst.conversation(uid, {'mode': 'market_search', 'topic_id': topic.id})
            send(uid, 'Enter all or part of the seller’s display name.')
        elif action in {'marketprofile', 'marketvouch', 'marketreport'}:
            topic = market_topic(parts[1])
            vendor_id = int(parts[2])
            if action == 'marketvouch':
                vouch_card(uid, rep.marketplace_seller(topic, vendor_id, uid))
            elif action == 'marketreport':
                report_prompt(uid, rep.marketplace_seller(topic, vendor_id, uid))
            else:
                profile = rep.seller_profile(topic, vendor_id, uid)
                rows = [[button('Vouch / Withdraw vouch', f'marketvouch:{topic.id}:{vendor_id}')],
                        [button('Report privately', f'marketreport:{topic.id}:{vendor_id}')]] if not profile.is_own else []
                if website := public_url('bst.seller_profile', fallback=False, code=topic.code, vendor_id=vendor_id):
                    rows.append([{'text': 'Open profile on the web', 'url': website}])
                rows.append([button('Marketplace', f'market:{topic.id}')])
                text = f'{profile.name}\n{profile.emoji} {profile.level} · {profile.count} active vouches'
                if profile.description:
                    text += f'\n{profile.description}'
                if profile.approved_at:
                    text += f'\nApproved on {profile.approved_at:%Y-%m-%d}'
                if profile.next_level:
                    name, remaining = profile.next_level
                    text += f'\nNext level: {name} ({remaining} more vouches)'
                if profile.rank_benefit:
                    allowance, minutes = profile.rank_benefit
                    text += f'\nRank benefit in this pool: {allowance} listings per {minutes} minutes'
                if profile.strikes is not None:
                    text += f'\n{profile.strikes} active strikes'
                    text += ''.join(f'\n• {summary}' for summary in profile.summaries)
                text += '\nSelling locations: ' + (', '.join(profile.locations[:10]) or 'None currently eligible')
                if len(profile.locations) > 10:
                    text += f' and {len(profile.locations) - 10} more'
                send(uid, text, rows)
        elif action == 'description':
            vendor = own_vendor(uid, parts[1])
            rep.require_membership(vendor.group, uid)
            if not vendor.is_approved or vendor.suspension_active:
                raise bst.BSTError('Your public profile is unavailable.')
            bst.conversation(uid, {'mode': 'public_description', 'vendor_id': vendor.id})
            send(uid, 'Enter up to 500 characters for members to see on your profile, or type clear.',
                 [[button('Cancel', f'self:{vendor.id}')]])
        elif action == 'home':
            home(uid)
        elif action == 'admins':
            admin_home(uid)
        elif action == 'self':
            applicant_card(uid, own_vendor(uid, parts[1]))
        elif action in {'answers', 'approvedanswers'}:
            vendor = own_vendor(uid, parts[1])
            review = applications.review(vendor)
            approved = action == 'approvedanswers'
            values = vendor.approved if approved else review['values']
            answer_card(uid, 'Approved answers' if approved else 'Application answers',
                        applications.answer_rows(review['config'], values), int(parts[2]) if len(parts) > 2 else 0,
                        lambda page: f'{action}:{vendor.id}:{page}', button('Back', f'self:{vendor.id}'))
        elif action in {'continue', 'fields', 'withdraw', 'withdrawconfirm', 'posting', 'sellertools'}:
            vendor = own_vendor(uid, parts[1])
            back = button('Back to application', f'self:{vendor.id}')
            if action == 'continue':
                if vendor.status in {'pending', 'revoked'}:
                    raise bst.BSTError('This application cannot be edited.')
                next_field(uid, vendor)
            elif action == 'fields':
                if vendor.status in {'pending', 'revoked'}:
                    raise bst.BSTError('This application cannot be edited.')
                fields = applications.questions(vendor.group)
                if bst.group_requires_verification(vendor):
                    fields.setdefault('email', 'Email')
                send(uid, 'Choose an answer to edit.', [
                    [button(label, f'edit:{vendor.id}:{field}')] for field, label in fields.items()
                ] + [[back]])
            elif action == 'withdraw':
                if vendor.status != 'pending' or vendor.version != int(parts[2]):
                    raise bst.BSTError('This application changed. Reopen it before continuing.')
                send(uid, 'Withdraw this submission from the review queue? Submit it again after editing.',
                     [[button('Confirm withdrawal', f'withdrawconfirm:{vendor.id}:{vendor.version}')], [back]])
            elif action == 'withdrawconfirm':
                bst.withdraw(vendor, int(parts[2]), uid)
                applicant_card(uid, vendor, feedback='Application withdrawn. Your answers are saved.')
            elif action == 'posting':
                rep.require_membership(vendor.group, uid)
                page = max(0, min(1000, int(parts[2])))
                topics = BSTTopic.query.filter_by(group_id=vendor.group_id, enabled=True).order_by(
                    BSTTopic.name, BSTTopic.id).offset(page * 6).limit(7).all()
                lines = ['Where can I post?' if topics else 'This group has no enabled selling locations.']
                rows = []
                for topic in topics[:6]:
                    eligibility = cooldowns.posting_eligibility(topic, vendor)
                    summary = eligibility.restriction or (
                        f'Next listing: {eligibility.next_at:%Y-%m-%d %H:%M} UTC' if eligibility.next_at
                        else f'Can post now · {eligibility.remaining} remaining' if eligibility.pool else 'Can post now')
                    if eligibility.pool and not eligibility.restriction:
                        allowance, minutes = ((eligibility.override.allowance, eligibility.override.interval_minutes)
                                              if eligibility.override else eligibility.ranked)
                        summary += f' · {allowance} per {minutes} min'
                    lines.append(f'{topic.name} — {summary}')
                if page:
                    rows.append([button('Previous', f'posting:{vendor.id}:{page - 1}')])
                if len(topics) > 6:
                    rows.append([button('Next', f'posting:{vendor.id}:{page + 1}')])
                send(uid, '\n'.join(lines), rows + [[back]])
            else:
                count, level = rep.reputation(vendor)
                rows = [[button('My Posting Cooldowns', f'cooldowns:{vendor.id}:0')],
                        [button('Reputation history', f'rephistory:{vendor.id}:0')],
                        [button('My active strikes', f'mystrikes:{vendor.id}:0')]]
                if vendor.is_approved and not vendor.suspension_active:
                    rows.append([button('Edit public seller description', f'description:{vendor.id}')])
                send(uid, f'Seller tools · {level} · {count} active vouches', rows + [[back]])
        elif action == 'edit':
            vendor = own_vendor(uid, parts[1])
            field = parts[2]
            fields = applications.questions(vendor.group)
            if bst.group_requires_verification(vendor):
                fields.setdefault('email', 'Email')
            if vendor.status in {'pending', 'revoked'} or field not in fields:
                raise bst.BSTError('This application cannot be edited.')
            bst.conversation(uid, {'mode': 'field', 'vendor_id': vendor.id, 'field': field, 'version': vendor.version})
            send(uid, 'Enter ' + fields[field] + ':', [[button('Cancel', f'self:{vendor.id}')]], reuse_prompt=True)
        elif action in {'apprules', 'appack'}:
            vendor = own_vendor(uid, parts[1])
            if action == 'appack':
                bst.acknowledge_rules(vendor, int(parts[2]), int(parts[3]))
                applicant_card(uid, vendor)
            else:
                rules = applications.definition(vendor.group)['rules']
                if not rules:
                    raise bst.BSTError('This community has no current rules acknowledgment.')
                send(uid, rules, [[button('I acknowledge these rules',
                                          f'appack:{vendor.id}:{vendor.group.application_revision}:{vendor.version}')],
                                  [button('Back', f'self:{vendor.id}')]])
        elif action == 'submit':
            vendor = own_vendor(uid, parts[1])
            rep.require_membership(vendor.group, uid)
            bst.submit(vendor, int(parts[2]))
            bst.conversation(uid, {})
            applicant_card(uid, vendor)
        elif action == 'verify':
            vendor = own_vendor(uid, parts[1])
            bst.send_verification(vendor)
            bst.conversation(uid, {'mode': 'email_code', 'vendor_id': vendor.id})
            send(uid, 'Enter the six-digit code sent to your email. It expires in 15 minutes.',
                 [[button('Back / Resend', f'self:{vendor.id}')]], reuse_prompt=True)
        elif action == 'admin':
            admin_card(uid, admin_topic(uid, parts[1]))
        elif action == 'locations':
            topic = admin_topic(uid, parts[1])
            page = max(0, min(1000, int(parts[2])))
            locations = BSTTopic.query.filter_by(group_id=topic.group_id).order_by(
                BSTTopic.name, BSTTopic.id).offset(page * 8).limit(9).all()
            rows = [[button(t.name + (' · active' if t.enabled else ' · draft'), f'admin:{t.id}')] for t in locations[:8]]
            if page:
                rows.append([button('Previous', f'locations:{topic.id}:{page - 1}')])
            if len(locations) > 8:
                rows.append([button('Next', f'locations:{topic.id}:{page + 1}')])
            rows.append([button('Back', f'admin:{topic.id}'), button('Communities', 'admins')])
            send(uid, 'Selling locations\nRun /bstsetup in a new location to add it.', rows)
        elif action == 'setup':
            setup_card(uid, admin_topic(uid, parts[1], 'manage_topics'))
        elif action in {'bsthealth', 'retrydeletions'}:
            topic = admin_topic(uid, parts[1])
            allowed = bst.management_permissions(uid, topic.chat_id)
            if not allowed.intersection({'audit', 'manage_topics'}):
                raise bst.BSTError('You do not have permission to view integration health.')
            if action == 'retrydeletions':
                health.retry_deletions(topic, uid=uid)
            permissions, counters = health.diagnostics(topic)
            rows = [[button('Retry failed deletions', f'retrydeletions:{topic.id}')]] if 'manage_topics' in allowed else []
            rows.append([button('Back', f'admin:{topic.id}')])
            send(uid, f'Integration health · {topic.name}\n{permissions}\n' +
                 '\n'.join(f'{label}: {count}' for label, count in counters.items()), rows)
        elif action == 'activate':
            topic = admin_topic(uid, parts[1], 'manage_topics')
            topic = bst.save_topic(topic.chat_id, topic.thread_id, topic.name, bst.options(topic), True,
                                   topic, int(parts[2]), uid=uid)
            setup_card(uid, topic)
        elif action in {'manage', 'savesetting'}:
            key = parts[2]
            setting = next((entry for entry in SETTINGS if entry[0] == key), None)
            if not setting:
                raise bst.BSTError('This setting is unavailable.')
            topic = admin_topic(uid, parts[1], setting[2])
            if action == 'savesetting':
                state = bst.conversation(uid)
                if (state.get('mode'), state.get('topic_id'), state.get('key')) != ('confirm_setting', topic.id, key):
                    raise bst.BSTError('This settings preview expired. Reopen the setting.')
                preview_token = state.get('preview_token')
                if key == 'pool' and (not preview_token or len(parts) != 4 or parts[3] != preview_token[:16]):
                    raise bst.BSTError('This cooldown preview expired. Reopen the setting.')
                save_admin_setting(topic, key, state['value'], uid, preview_token=preview_token)
                bst.conversation(uid, {})
                admin_card(uid, topic)
            elif key in SETTING_INPUT:
                prompt = SETTING_INPUT[key]
                if key == 'pool':
                    pools = BSTCooldownPool.query.filter_by(group_id=topic.group_id).order_by(
                        BSTCooldownPool.id).limit(20).all()
                    prompt += '\n' + '\n'.join(f'{pool.id} · {pool.name} · {pool.allowance} per {pool.interval_minutes}m' for pool in pools)
                bst.conversation(uid, {'mode': 'admin_setting', 'topic_id': topic.id, 'key': key})
                send(uid, prompt, [[button('Cancel', f'admin:{topic.id}')]])
            elif key == 'tags':
                from . import bst_tags
                if len(parts) == 4:
                    option = parts[3]
                    if option in {'on', 'off'}:
                        bst_tags.configure(topic, uid=uid, enabled=option == 'on')
                    elif option in {'preserve', 'replace'}:
                        bst_tags.configure(topic, uid=uid, conflict=option)
                    elif option == 'resync':
                        bst_tags.configure(topic, uid=uid, force=True)
                states = db.session.query(BSTVendor.tag_sync_status, db.func.count()).filter(
                    BSTVendor.group_id == topic.group_id).group_by(BSTVendor.tag_sync_status).all()
                status = '\n'.join(f'{name}: {count}' for name, count in states if name)
                next_state = 'off' if topic.group.sync_tags else 'on'
                next_conflict = 'preserve' if topic.group.tag_conflict_policy == 'replace' else 'replace'
                send(uid, f'Member tags · {topic.name}\nSync: {"on" if topic.group.sync_tags else "off"}'
                     f'\nConflicts: {topic.group.tag_conflict_policy}\n{status}', [
                         [button(f'Turn sync {next_state}', f'manage:{topic.id}:tags:{next_state}')],
                         [button(f'Use {next_conflict} policy', f'manage:{topic.id}:tags:{next_conflict}')],
                         [button('Resynchronize managed sellers', f'manage:{topic.id}:tags:resync')],
                         [button('Back', f'admin:{topic.id}')],
                     ])
            else:
                flag = {'directory': 'show_directory', 'leaderboard': 'show_leaderboard',
                        'visibility': 'show_strike_count'}[key]
                if len(parts) == 4 and parts[3] in {'on', 'off', 'counts', 'summaries'}:
                    settings = {name: getattr(topic.group, name) for name in ('show_directory', 'show_leaderboard', 'show_strike_count')}
                    settings[flag] = parts[3] != 'off'
                    if key == 'visibility' and parts[3] in {'counts', 'summaries'}:
                        settings['show_strike_summaries'] = parts[3] == 'summaries'
                    rep.configure_marketplace(topic, uid=uid, **settings)
                    admin_card(uid, topic)
                else:
                    state = 'on' if getattr(topic.group, flag) else 'off'
                    next_state = 'off' if state == 'on' else 'on'
                    rows = [[button(f'Turn {next_state}', f'manage:{topic.id}:{key}:{next_state}')]]
                    if key == 'visibility':
                        rows.append([button('Counts only', f'manage:{topic.id}:{key}:counts'),
                                     button('Counts and approved summaries', f'manage:{topic.id}:{key}:summaries')])
                    rows.append([button('Back', f'admin:{topic.id}')])
                    send(uid, f'{setting[1]} is {state}.', rows)
        elif action == 'config':
            config_card(uid, admin_topic(uid, parts[1]))
        elif action == 'toggle':
            key = parts[2]
            topic = admin_topic(uid, parts[1], 'manage_topics' if key == 'enabled' else 'listing_rules')
            if key not in bst.OPTIONS and key != 'enabled':
                raise bst.BSTError('Unknown setting.')
            values = bst.options(topic)
            enabled = topic.enabled
            if key == 'enabled':
                enabled = not enabled
            else:
                values[key] = not values[key]
            bst.save_topic(topic.chat_id, topic.thread_id, topic.name, values, enabled, topic, int(parts[3]), uid=uid)
            config_card(uid, topic)
        elif action == 'rename':
            topic = admin_topic(uid, parts[1], 'manage_topics')
            bst.conversation(uid, {'mode': 'rename', 'topic_id': topic.id, 'version': topic.version})
            send(uid, 'Enter a short label for this BST topic:')
        elif action == 'list':
            topic = admin_topic(uid, parts[1], 'view_applications')
            vendor_list(uid, topic, parts[2], int(parts[3]))
        elif action in {'reviewalerts', 'alertmode', 'alertreminder'}:
            topic = admin_topic(uid, parts[1], 'view_applications')
            pref = alerts.preference(topic, uid, mode=parts[2] if action == 'alertmode' else None,
                                     reminder_hours=int(parts[2]) if action == 'alertreminder' else None)
            mode = pref.mode if pref else None
            hours = pref.reminder_hours if pref else 0
            labels = {'immediate': 'Immediate', 'digest': 'Hourly digest', 'off': 'Off'}
            text = f'Review alerts · {topic.name}\nDelivery: {labels.get(mode, "Use existing reviewer defaults")}'
            text += f'\nOverdue reminder for new submissions: {"After " + str(hours) + " hours" if hours else "Off"}'
            rows = [[button(label, f'alertmode:{topic.id}:{value}')] for value, label in labels.items()]
            rows.append([button(label, f'alertreminder:{topic.id}:{value}') for value, label in
                         [(0, 'No reminder'), (24, '24h'), (72, '72h')]])
            send(uid, text, rows + [[button('Back', f'admin:{topic.id}')]], authorization=(topic, 'view_applications'))
        elif action == 'groupappeals':
            topic = admin_topic(uid, parts[1], 'reverse_strike')
            page = max(0, min(1000, int(parts[2])))
            appeals = seller_moderation.pending_appeals(topic.group_id).order_by(BSTEvent.id).offset(page * 8).limit(9).all()
            rows = [[button(f'Appeal #{item.id}', f'appealview:{item.vendor_id}:{item.id}')] for item in appeals[:8]]
            if page:
                rows.append([button('Previous', f'groupappeals:{topic.id}:{page - 1}')])
            if len(appeals) > 8:
                rows.append([button('Next', f'groupappeals:{topic.id}:{page + 1}')])
            send(uid, 'Open strike appeals' if appeals else 'No open strike appeals.', rows + [
                [button('Back', f'admin:{topic.id}')]
            ], authorization=(topic, 'reverse_strike'))
        elif action in {'view', 'decide', 'details', 'reviewconfirm', 'reviewfield', 'sellermanage', 'nextreview'}:
            vendor = db.session.get(BSTVendor, int(parts[1]))
            if vendor is None:
                raise bst.BSTError('Application not found.')
            if action in {'reviewconfirm', 'reviewfield'}:
                state = bst.conversation(uid)
                if (state.get('mode') != 'review_confirmation' or state.get('vendor_id') != vendor.id
                        or state.get('token') != parts[2] or vendor.version != state.get('version')):
                    raise bst.BSTError('That confirmation is no longer current. Reopen the application.')
                bst.require_manager(vendor.topic, uid, permission=bst.DECISION_PERMISSIONS[state['action']])
                if action == 'reviewfield':
                    field = parts[3]
                    fields = state.get('fields', [])
                    fields = [key for key in fields if key != field] if field in fields else [*fields, field]
                    bst.review_message(vendor, 'changes', state['reason'], fields)
                    state = dict(state, fields=fields)
                    bst.conversation(uid, state)
                    review_confirmation(uid, vendor, state)
                else:
                    bst.decide(vendor, state['action'], state['version'], state.get('reason', ''), uid=uid,
                               requested_fields=state.get('fields', []))
                    bst.conversation(uid, {})
                    review_receipt(uid, vendor, state['queue_page'], 'Decision saved. Applicant notification queued.')
            elif action == 'decide':
                decision = parts[2]
                bst.require_manager(vendor.topic, uid, permission=bst.DECISION_PERMISSIONS[decision])
                version = int(parts[3])
                page = int(parts[4]) if len(parts) > 4 else -1
                if decision in {'approve', 'deny', 'changes'}:
                    if vendor.status != 'pending' or vendor.version != version:
                        raise bst.BSTError('This application changed. Reopen it before reviewing.')
                    state = {'mode': 'review_confirmation' if decision == 'approve' else 'review_reason',
                             'vendor_id': vendor.id, 'action': decision, 'version': version, 'queue_page': page,
                             'token': secrets.token_urlsafe(8)}
                    bst.conversation(uid, state)
                    if decision == 'approve':
                        review_confirmation(uid, vendor, state)
                    else:
                        send(uid, 'Enter the reason to share with the applicant.',
                             [[button('Cancel', f'view:{vendor.id}:{page}')]], reuse_prompt=True)
                else:
                    bst.conversation(uid, {'mode': 'decision', 'vendor_id': vendor.id, 'action': decision, 'version': version})
                    prompt = ('Enter hours | reason for a temporary suspension, or just the reason for an indefinite suspension.'
                              if decision == 'suspend' else 'Enter the reason to share with the applicant:')
                    send(uid, prompt, [[button('Cancel', f'sellermanage:{vendor.id}:{page}')]])
            else:
                bst.require_manager(vendor.topic, uid)
                if action == 'details':
                    review = applications.review(vendor)
                    page = int(parts[3]) if len(parts) > 3 else -1
                    approved = len(parts) > 4 and parts[4] == 'old'
                    kind = 'old' if approved else 'new'
                    fields = (applications.answer_rows(review['config'], vendor.approved) if approved else review['fields'])
                    extra = (review['config']['rules'],) if not approved and review['config']['rules'] else ()
                    answer_card(uid, 'Approved profile' if approved else 'Application answers', fields,
                                int(parts[2]) if len(parts) > 2 else 0,
                                lambda index: f'details:{vendor.id}:{index}:{page}:{kind}',
                                button('Back to review', f'view:{vendor.id}:{page}'), extra=extra,
                                authorization=(vendor.topic, 'view_applications'))
                else:
                    page = int(parts[2]) if len(parts) > 2 else -1
                    if action == 'nextreview':
                        next_vendor = applications.next_pending(
                            vendor, bst.group_vendors(vendor.topic).filter_by(status='pending'))
                        if next_vendor is None:
                            review_receipt(uid, vendor, page, 'No pending applications in this group.', has_next=False)
                            return
                        vendor = next_vendor
                    admin_vendor_card(uid, vendor, page, management=action == 'sellermanage')
        elif action == 'mode':
            topic = admin_topic(uid, parts[1], 'applications')
            if len(parts) == 3:
                bst.set_approval_mode(topic, parts[2], uid=uid)
                admin_card(uid, topic)
            else:
                send(uid, 'Choose the seller approval process for the whole group.', [
                    [button('Require an application', f'mode:{topic.id}:formal')],
                    [button('Direct administrator approval', f'mode:{topic.id}:simple')],
                    [button('Back', f'admin:{topic.id}')],
                ])
        elif action == 'delegate':
            topic = admin_topic(uid, parts[1], 'delegate')
            bst.conversation(uid, {'mode': 'delegate', 'topic_id': topic.id})
            grants = BSTGroupDelegate.query.filter_by(group_id=topic.group_id).order_by(
                BSTGroupDelegate.telegram_user_id).limit(15).all()
            current = '\n'.join(f'{grant.telegram_user_id} · {", ".join(grant.permissions)}' for grant in grants)
            send(uid, 'Enter the Telegram user ID followed by a role or individual permission keys. Roles: '
                 + ', '.join(bst.ROLES) + '. Enter the ID alone to revoke.\n'
                 + '\n'.join(f'{key} · {label}' for key, label in bst.DELEGATED_PERMISSIONS.items())
                 + (f'\nCurrent grants\n{current}' if current else ''),
                 [[button('Cancel', f'admin:{topic.id}')]])
        elif action == 'create':
            topic = admin_topic(uid, parts[1], 'preapprove')
            bst.conversation(uid, {'mode': 'create', 'topic_id': topic.id, 'data': {}, 'field': 'telegram_user_id'})
            send(uid, 'Enter the vendor’s numeric Telegram user ID:', [[button('Cancel', f'admin:{topic.id}')]])
        elif action == 'preapprove':
            topic = admin_topic(uid, parts[1], 'preapprove')
            state = bst.conversation(uid)
            if state.get('mode') != 'create_preview' or state.get('topic_id') != topic.id:
                raise bst.BSTError('This vendor draft expired. Start again.')
            data = state['data']
            vendor = bst.preapprove(topic, data['telegram_user_id'], data, uid=uid)
            bst.conversation(uid, {})
            admin_vendor_card(uid, vendor)
        elif action in {'link', 'post', 'pin'}:
            topic = admin_topic(uid, parts[1], 'manage_topics')
            link = bst.topic_link(topic)
            if not link:
                raise bst.BSTError('Configure the Telegram bot username in GTM first.')
            if action == 'link':
                send(uid, f'{topic.name}\nApplication link:\n{link}', [[button('Post onboarding card', f'post:{topic.id}')],
                     [button('Post and pin onboarding card', f'pin:{topic.id}')], [button('Back', f'admin:{topic.id}')]])
            else:
                enabled = [label for key, (label, _) in bst.OPTIONS.items() if bst.options(topic)[key]]
                sent = send_telegram_interactive_message(topic.chat_id,
                    f'{topic.name}: vendor listings only. Apply and wait for approval before posting. Approval lasts until revoked.\n'
                    + '\n'.join(enabled), message_thread_id=bst.outgoing_thread(topic),
                    reply_markup={'inline_keyboard': [[{'text': 'Apply to Sell / My Application', 'url': link}]]},
                    continuation={'kind': 'bst_onboarding', 'topic': topic.id, 'chat': str(topic.chat_id),
                                  'thread': topic.thread_id, 'user': str(uid), 'pin': action == 'pin'},
                    report_deferral=True)
                if not sent:
                    raise bst.BSTError('Unable to post the onboarding card. Check bot permissions.')
                from .telegram_response_workflows import record_onboarding
                from .telegram_responses import enqueue_response
                recorded = record_onboarding(topic, sent, str(uid), action == 'pin', enqueue_response)
                db.session.commit()
                if action == 'pin':
                    return 'Card posted. Pinning queued.' if recorded else 'Card posted, but pinning could not be queued.'
        else:
            raise bst.BSTError('Unknown BST action.')
        return 'Updated.'
    except (bst.BSTError, ValueError, TypeError, IndexError, KeyError) as exc:
        db.session.rollback()
        return str(exc) or 'Invalid BST request. Reopen /bst or /bstadmin.'
