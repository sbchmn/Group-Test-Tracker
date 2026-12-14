"""Private Telegram application and administration menus for BST."""
from datetime import datetime

from . import db
from .models import BSTSellerStrike, BSTTopic, BSTVendor, BSTVouch, User
from . import bst_service as bst
from . import bst_reputation as rep
from . import bst_seller_moderation as seller_moderation
from .notifications import (
    send_telegram_interactive_message, delete_telegram_message_outcome, _telegram_api_post,
)


def button(text, data):
    return {'text': text[:64], 'callback_data': 'bs:' + data}


def send(uid, text, rows=None):
    state = bst.conversation(uid)
    if state:
        message_id = send_telegram_interactive_message(
            uid, text[:4096], reply_markup={'inline_keyboard': rows} if rows else None,
            continuation={'kind': 'bst_prompt', 'user': str(uid), 'state': state},
        )
    else:
        message_id = send_telegram_interactive_message(
            uid, text[:4096], reply_markup={'inline_keyboard': rows} if rows else None,
            continuation={'kind': 'plain'},
        )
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
    send(uid, 'Your BST applications. Use a group’s pinned Apply to Sell button to apply there.',
         [[button(f'{v.topic.name}: {v.status}', f'self:{v.id}')] for v in vendors])


def applicant_card(uid, vendor):
    data = vendor.draft or {}
    text = f'BST application: {vendor.topic.name}\nTelegram ID: {vendor.telegram_user_id}\nStatus: {vendor.status}'
    if vendor.is_approved:
        count, level = rep.reputation(vendor)
        text += f'\nReputation: {level} · {count} active vouches'
        different = any(data.get(field) != vendor.approved.get(field) for field in bst.FIELDS)
        text += '\nYour previously approved information remains active; the changes below are not yet approved.' if different else '\nApproved until revoked.'
        if vendor.suspension_active:
            text += '\nYour seller privileges are suspended in this group.'
        elif not bst.eligible(vendor):
            text += '\nVerify the approved email before posting in this topic.'
    if vendor.reason:
        text += '\nAdmin reason: ' + vendor.reason[:600]
    for field, label in bst.FIELDS.items():
        text += f'\n\n{label}: {data.get(field, "Not provided")[:250]}'
    rows = [[button('View complete application', f'answers:{vendor.id}')]]
    if vendor.approved:
        rows.append([button('View approved information', f'approvedanswers:{vendor.id}')])
    if vendor.status != 'revoked':
        rows.extend([[button('Edit ' + label, f'edit:{vendor.id}:{field}')] for field, label in bst.FIELDS.items()])
        if bst.group_requires_verification(vendor):
            rows.append([button('Verify email / Send code', f'verify:{vendor.id}')])
        if vendor.status != 'pending' and vendor.group.approval_mode == 'formal':
            rows.append([button('Submit for review', f'submit:{vendor.id}:{vendor.version}')])
    rows.append([button('My applications', 'home')])
    send(uid, text, rows)


def next_field(uid, vendor):
    missing = next((field for field in bst.FIELDS if not vendor.draft.get(field)), None)
    if missing:
        bst.conversation(uid, {'mode': 'field', 'vendor_id': vendor.id, 'field': missing, 'version': vendor.version})
        send(uid, f'{vendor.topic.name}\nEnter {bst.FIELDS[missing].lower()}:', [[button('Cancel / View application', f'self:{vendor.id}')]])
    else:
        bst.conversation(uid, {})
        applicant_card(uid, vendor)


def admin_home(uid):
    # Do not expose configured private group names to non-administrators.
    checks = {}
    rows = []
    for topic in BSTTopic.query.order_by(BSTTopic.name).all():
        if topic.chat_id not in checks:
            checks[topic.chat_id] = bst.can_manage(uid, topic.chat_id)
        if checks[topic.chat_id]:
            rows.append([button(topic.name, f'admin:{topic.id}')])
    send(uid, 'B/S/T administration. Choose a topic. To add one, run /bstadmin in that group topic, '
         'or send /bstadmin <group_chat_id> <topic_id> here.', rows[:80])


def admin_card(uid, topic):
    allowed = bst.management_permissions(uid, topic.chat_id)
    if not allowed:
        raise bst.BSTError('You do not have permission to manage this group.')
    rows = []
    if 'sellers' in allowed:
        count = bst.group_vendors(topic).filter_by(status='pending').count()
        rows.extend([[button(f'Pending ({count})', f'list:{topic.id}:pending:0')],
                     [button('Approved vendors', f'list:{topic.id}:approved:0'), button('All vendors', f'list:{topic.id}:all:0')],
                     [button('Create and approve vendor', f'create:{topic.id}')]])
    if 'topics' in allowed:
        rows.extend([[button('Topic settings', f'config:{topic.id}')],
                     [button('Approval mode: ' + topic.group.approval_mode, f'mode:{topic.id}')],
                     [button('Application link / Onboarding card', f'link:{topic.id}')]])
    if 'delegate' in allowed:
        rows.append([button('Delegate group permissions', f'delegate:{topic.id}')])
    rows.append([button('Other topics', 'admins')])
    send(uid, f'B/S/T: {topic.name}\nChat: {topic.chat_id} / Topic: {topic.thread_id}\n'
         f'Enforcement: {"Enabled" if topic.enabled else "Disabled"}', rows)


def config_card(uid, topic):
    values = bst.options(topic)
    rows = [[button(f'{"ON" if values[key] else "OFF"}: {label}', f'toggle:{topic.id}:{key}:{topic.version}')] for key, (label, _) in bst.OPTIONS.items()]
    rows.insert(0, [button('Disable enforcement' if topic.enabled else 'Enable enforcement', f'toggle:{topic.id}:enabled:{topic.version}')])
    rows.extend([[button('Rename topic label', f'rename:{topic.id}')], [button('Back', f'admin:{topic.id}')]])
    send(uid, f'{topic.name}: topic settings\nOnly approved vendors may post. Approval never bypasses these rules. '
         'Dependent options must be configured together: enable photos before albums, and captions before requiring captions.', rows)


def admin_vendor_card(uid, vendor):
    bst.require_manager(vendor.topic, uid)
    text = f'{vendor.topic.name}\nVendor #{vendor.id} / Telegram ID: {vendor.telegram_user_id}\n'
    text += f'Status: {vendor.status}; posting approval: {"active" if vendor.is_approved else "none"}\nRevision: {vendor.version}'
    for field, label in bst.FIELDS.items():
        text += f'\n\n{label}: {vendor.draft.get(field, "Not provided")[:250]}'
    if vendor.reason:
        text += '\n\nLast reason: ' + vendor.reason[:600]
    if vendor.is_approved and vendor.draft != {key: value for key, value in vendor.approved.items() if key != 'email_verified'}:
        text += '\n\nA prior approved profile remains active; use GTM to compare the full profiles.'
    rows = [[button('Full application / Approved profile', f'details:{vendor.id}')]]
    if vendor.status == 'pending':
        rows.append([button('Approve', f'decide:{vendor.id}:approve:{vendor.version}'),
                     button('Request changes', f'decide:{vendor.id}:changes:{vendor.version}')])
        rows.append([button('Deny', f'decide:{vendor.id}:deny:{vendor.version}')])
    if vendor.is_approved:
        rows.append([button('Revoke approval', f'decide:{vendor.id}:revoke:{vendor.version}')])
    if vendor.status == 'revoked':
        rows.append([button('Restore approval', f'decide:{vendor.id}:restore:{vendor.version}')])
    if vendor.suspended:
        rows.append([button('Lift suspension', f'decide:{vendor.id}:reinstate:{vendor.version}')])
    else:
        rows.append([button('Suspend seller', f'decide:{vendor.id}:suspend:{vendor.version}')])
    rows.append([button('Back to topic', f'admin:{vendor.topic_id}')])
    send(uid, text, rows)


def configure_from_command(uid, chat_id, thread_id, name=None):
    if not bst.can_manage(uid, str(chat_id)):
        raise bst.BSTError('Only group admins and linked GTM admins can configure BST.')
    try:
        thread_id = int(thread_id)
    except (TypeError, ValueError):
        raise bst.BSTError('Run /bstadmin inside a forum topic, or DM /bstadmin <group_chat_id> <topic_id>.') from None
    topic = BSTTopic.query.filter_by(chat_id=str(chat_id), thread_id=int(thread_id)).first()
    if topic is None:
        topic = bst.save_topic(chat_id, thread_id, name or f'BST {chat_id} / {thread_id}', {}, False, uid=uid)
    return topic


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
    rows = []
    if topic.group.show_directory:
        rows.extend([[button('Seller directory', f'marketlist:{topic.id}:directory:0')],
                     [button('Newest sellers', f'marketlist:{topic.id}:newest:0')],
                     [button('Search sellers', f'marketsearch:{topic.id}')]])
    if topic.group.show_leaderboard:
        rows.append([button('Reputation leaderboard', f'marketlist:{topic.id}:leaderboard:0')])
    send(uid, f'Marketplace · {topic.name}', rows)


def report_prompt(uid, vendor):
    if uid == vendor.telegram_user_id or not vendor.approved:
        raise bst.BSTError('This seller cannot be reported from this screen.')
    rep.require_membership(vendor.group, uid)
    bst.conversation(uid, {'mode': 'seller_report', 'vendor_id': vendor.id})
    send(uid, 'Describe what happened in 1,500 characters or fewer. This report is visible to marketplace '
         'administrators. Omit payment, shipping, and other sensitive details.',
         [[button('Cancel', 'home')]])


def market_topic(topic_id):
    topic = db.session.get(BSTTopic, int(topic_id))
    if not topic or not topic.enabled or not (topic.group.show_directory or topic.group.show_leaderboard):
        raise bst.BSTError('This marketplace is unavailable.')
    return topic


def market_list(uid, topic, view, page, search=''):
    if not 0 <= page <= 10000:
        raise bst.BSTError('This marketplace page is unavailable.')
    sellers = rep.marketplace_sellers(topic, uid, view, page, search)
    rows = []
    for number, (seller, count) in enumerate(sellers[:8], start=1 + page * 8):
        _, rank, emoji, _ = rep.current_level(seller, count)
        name = seller.approved.get('vendor_name') or 'Seller'
        label = f'{number}. ' if view == 'leaderboard' else ''
        rows.append([button(f'{label}{name} · {emoji} {rank} · {count}', f'marketprofile:{topic.id}:{seller.id}')])
    navigation = []
    if page > 0:
        navigation.append(button('Previous', f'marketlist:{topic.id}:{view}:{page - 1}'))
    if len(sellers) > 8:
        navigation.append(button('Next', f'marketlist:{topic.id}:{view}:{page + 1}'))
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
    if command in {'/vouch', '/report'} and not private:
        topic = BSTTopic.query.filter_by(chat_id=str(chat.get('id')),
                                        thread_id=message.get('message_thread_id'), enabled=True).first()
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
            _telegram_api_post('sendMessage', payload, personal=True, require_private_interaction=True)
            return True
        send_telegram_interactive_message(str(chat['id']), text, message_thread_id=topic.thread_id,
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
    if private and command in {'/start', '/help'} and not args and BSTTopic.query.filter_by(enabled=True).first():
        if User.query.filter_by(telegram_user_id=uid).first() is None:
            send(uid, 'For BST, use your group’s Apply to Sell button to apply, or /bst to view your applications. '
                 'BST applicants do not need a GTM account. Group admins can use /bstadmin. '
                 'To use GTM group-test features, generate a Telegram link token from your GTM profile.',
                 [[button('My BST applications', 'home')], [button('BST administration', 'admins')]])
            return True
    is_start = command == '/start' and (args.startswith('bst_') or args.startswith('bsa_'))
    if command in {'/bst', '/bstadmin'} or is_start:
        try:
            if not private:
                topic = BSTTopic.query.filter_by(chat_id=str(chat.get('id')), thread_id=message.get('message_thread_id')).first()
                if command == '/bstadmin':
                    topic = configure_from_command(uid, chat['id'], message.get('message_thread_id'),
                                                   f'{chat.get("title", "BST")} / {message.get("message_thread_id")}')
                if topic is None:
                    return False
                if topic.enabled:
                    from .telegram_interactions import queue_message_cleanup
                    deletion = delete_telegram_message_outcome(str(chat['id']), message.get('message_id'))
                    if deletion.deferred or deletion.uncertain:
                        queue_message_cleanup(chat['id'], message.get('message_id'), outcome=deletion)
                link = bst.topic_link(topic, admin=command == '/bstadmin')
                if link:
                    links = [[{'text': 'B/S/T Admin' if command == '/bstadmin' else 'Apply to Sell / My Application', 'url': link}]]
                    if command == '/bst' and (topic.group.show_directory or topic.group.show_leaderboard):
                        links.append([{'text': 'Marketplace', 'url': link.rsplit('=', 1)[0] + '=bsm_' + topic.code}])
                    sent = send_telegram_interactive_message(str(chat['id']), 'Open the bot privately to manage BST.' if command == '/bstadmin' else 'Apply or check your BST application in the bot.',
                        message_thread_id=message.get('message_thread_id'), reply_markup={'inline_keyboard': links},
                        continuation={'kind': 'bst_command_reminder', 'topic': topic.id, 'chat': str(chat['id']),
                                      'thread': topic.thread_id, 'user': uid})
                    if sent:
                        from .bst_moderation import remember
                        from datetime import timedelta
                        remember(topic, sent, uid, 'reminder', due=datetime.utcnow() + timedelta(seconds=60))
                return True
            bst.conversation(uid, {})
            if is_start:
                prefix, code = args.split('_', 1)
                topic = BSTTopic.query.filter_by(code=code).first()
                if topic is None:
                    raise bst.BSTError('This BST application link is unavailable. Ask a group admin for the current link.')
                if prefix == 'bsa':
                    admin_card(uid, topic)
                else:
                    if not topic.enabled:
                        raise bst.BSTError('This BST topic is currently disabled.')
                    vendor = bst.get_vendor(topic, uid, (message.get('from') or {}).get('username'))
                    if vendor.status == 'draft' and vendor.group.approval_mode == 'formal':
                        next_field(uid, vendor)
                    else:
                        applicant_card(uid, vendor)
            elif command == '/bstadmin':
                if args:
                    parts = args.split()
                    if len(parts) != 2:
                        raise bst.BSTError('Use /bstadmin <group_chat_id> <topic_id>.')
                    topic = configure_from_command(uid, parts[0], parts[1])
                    admin_card(uid, topic)
                else:
                    admin_home(uid)
            else:
                home(uid)
        except (bst.BSTError, ValueError, TypeError) as exc:
            db.session.rollback()
            if private:
                send(uid, str(exc))
            elif command == '/bstadmin' and bst.can_manage(uid, str(chat.get('id'))):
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
    try:
        mode = state.get('mode')
        if mode == 'field':
            vendor = own_vendor(uid, state['vendor_id'])
            bst.save_answer(vendor, state['field'], text, state['version'])
            if vendor.group.approval_mode == 'formal':
                next_field(uid, vendor)
            else:
                bst.conversation(uid, {})
                applicant_card(uid, vendor)
        elif mode == 'email_code':
            vendor = own_vendor(uid, state['vendor_id'])
            bst.verify_email(vendor, text)
            bst.conversation(uid, {})
            send(uid, 'Email verified.')
            applicant_card(uid, vendor)
        elif mode == 'decision':
            vendor = db.session.get(BSTVendor, state['vendor_id'])
            if vendor is None:
                raise bst.BSTError('Application not found.')
            bst.decide(vendor, state['action'], state['version'], text, uid=uid)
            bst.conversation(uid, {})
            admin_vendor_card(uid, vendor)
        elif mode == 'rename':
            topic = admin_topic(uid, state['topic_id'], 'topics')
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
        elif mode == 'market_search':
            topic = market_topic(state['topic_id'])
            search = text.strip()[:80]
            bst.conversation(uid, {'mode': 'market_results', 'topic_id': topic.id, 'search': search})
            market_list(uid, topic, 'directory', 0, search)
        elif mode == 'seller_report':
            vendor = db.session.get(BSTVendor, state['vendor_id'])
            if not vendor:
                raise bst.BSTError('This seller is no longer available.')
            seller_moderation.report(vendor, uid, text)
            bst.conversation(uid, {})
            send(uid, 'Your private report was submitted to marketplace administrators.')
        elif mode == 'create':
            topic = admin_topic(uid, state['topic_id'], 'sellers')
            data = dict(state.get('data') or {})
            field = state['field']
            data[field] = bst.telegram_id(text) if field == 'telegram_user_id' else bst.validate_answer(field, text)
            fields = ['telegram_user_id', *bst.FIELDS] if topic.group.approval_mode == 'formal' else ['telegram_user_id']
            following = next((key for key in fields if key not in data), None)
            if following:
                state.update(data=data, field=following)
                bst.conversation(uid, state)
                send(uid, 'Enter ' + bst.FIELDS.get(following, 'numeric Telegram user ID') + ':', [[button('Cancel', f'admin:{topic.id}')]])
            else:
                state.update(data=data, mode='create_preview')
                bst.conversation(uid, state)
                summary = '\n'.join(f'{bst.FIELDS.get(key, "Telegram ID")}: {value}' for key, value in data.items())
                send(uid, f'Create and approve vendor for {topic.name}?\n{summary}\n'
                     + ('Email verification will still be required before posting.' if bst.options(topic)['verify_email'] else ''),
                     [[button('Create and approve', f'preapprove:{topic.id}')], [button('Cancel', f'admin:{topic.id}')]])
        else:
            return False
    except (bst.BSTError, ValueError, TypeError) as exc:
        db.session.rollback()
        send(uid, str(exc) + '\nUse /bst or /bstadmin to return to the menu.')
    return True


def handle_callback(query):
    uid = str((query.get('from') or {}).get('id') or '')
    chat = (query.get('message') or {}).get('chat') or {}
    if not uid or chat.get('type') != 'private' or str(chat.get('id')) != uid:
        return 'Open /bst or /bstadmin in a private chat with the bot.'
    parts = str(query.get('data') or '').split(':')[1:]
    try:
        action = parts[0]
        if action in {'home', 'admins', 'self', 'admin', 'config', 'list', 'view', 'details', 'answers', 'approvedanswers', 'link'}:
            bst.conversation(uid, {})
        if action == 'vouch':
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
            market_list(uid, topic, parts[2], int(parts[3]), search)
        elif action == 'marketsearch':
            topic = market_topic(parts[1])
            rep.require_membership(topic.group, uid)
            if not topic.group.show_directory:
                raise bst.BSTError('The seller directory is disabled.')
            bst.conversation(uid, {'mode': 'market_search', 'topic_id': topic.id})
            send(uid, 'Enter all or part of the seller’s display name.')
        elif action in {'marketprofile', 'marketvouch', 'marketreport'}:
            topic = market_topic(parts[1])
            rep.require_membership(topic.group, uid)
            vendor = db.session.get(BSTVendor, int(parts[2]))
            if not vendor or vendor.group_id != topic.group_id or not vendor.is_approved or vendor.suspension_active:
                raise bst.BSTError('This seller profile is unavailable.')
            if action == 'marketvouch':
                vouch_card(uid, vendor)
            elif action == 'marketreport':
                report_prompt(uid, vendor)
            else:
                count, level = rep.reputation(vendor)
                rows = [[button('Vouch / Withdraw vouch', f'marketvouch:{topic.id}:{vendor.id}')]] if uid != vendor.telegram_user_id else []
                if uid != vendor.telegram_user_id:
                    rows.append([button('Report privately', f'marketreport:{topic.id}:{vendor.id}')])
                rows.append([button('Marketplace', f'market:{topic.id}')])
                text = f'{vendor.approved.get("vendor_name") or "Seller"}\n{level} · {count} active vouches'
                if topic.group.show_strike_count:
                    strikes = BSTSellerStrike.query.filter_by(vendor_id=vendor.id, kind='strike', removed_at=None).count()
                    text += f'\n{strikes} active strikes'
                send(uid, text, rows)
        elif action == 'home':
            home(uid)
        elif action == 'admins':
            admin_home(uid)
        elif action == 'self':
            applicant_card(uid, own_vendor(uid, parts[1]))
        elif action in {'answers', 'approvedanswers'}:
            vendor = own_vendor(uid, parts[1])
            data = vendor.approved if action == 'approvedanswers' else vendor.draft
            for field, label in bst.FIELDS.items():
                send(uid, f'{label}:\n{data.get(field, "Not provided")}')
            if vendor.reason:
                send(uid, 'Admin reason:\n' + vendor.reason)
            applicant_card(uid, vendor)
        elif action == 'edit':
            vendor = own_vendor(uid, parts[1])
            field = parts[2]
            if vendor.status == 'revoked' or field not in bst.FIELDS:
                raise bst.BSTError('This application cannot be edited.')
            bst.conversation(uid, {'mode': 'field', 'vendor_id': vendor.id, 'field': field, 'version': vendor.version})
            send(uid, 'Enter ' + bst.FIELDS[field] + ':', [[button('Cancel', f'self:{vendor.id}')]])
        elif action == 'submit':
            vendor = own_vendor(uid, parts[1])
            bst.submit(vendor, int(parts[2]))
            bst.conversation(uid, {})
            applicant_card(uid, vendor)
        elif action == 'verify':
            vendor = own_vendor(uid, parts[1])
            bst.send_verification(vendor)
            bst.conversation(uid, {'mode': 'email_code', 'vendor_id': vendor.id})
            send(uid, 'Enter the six-digit code sent to your email. It expires in 15 minutes.', [[button('Back / Resend', f'self:{vendor.id}')]])
        elif action == 'admin':
            admin_card(uid, admin_topic(uid, parts[1]))
        elif action == 'config':
            config_card(uid, admin_topic(uid, parts[1], 'topics'))
        elif action == 'toggle':
            topic = admin_topic(uid, parts[1], 'topics')
            key = parts[2]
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
            topic = admin_topic(uid, parts[1], 'topics')
            bst.conversation(uid, {'mode': 'rename', 'topic_id': topic.id, 'version': topic.version})
            send(uid, 'Enter a short label for this BST topic:')
        elif action == 'list':
            topic = admin_topic(uid, parts[1], 'sellers')
            kind, page = parts[2], max(0, int(parts[3]))
            query = bst.group_vendors(topic)
            if kind == 'approved':
                query = query.filter_by(is_approved=True)
            elif kind == 'pending':
                query = query.filter_by(status='pending')
            elif kind != 'all':
                raise bst.BSTError('Unknown vendor filter.')
            vendors = query.order_by(BSTVendor.created_at, BSTVendor.id).offset(page * 8).limit(9).all()
            rows = [[button(f'{v.draft.get("vendor_name") or v.telegram_user_id}: {v.status}', f'view:{v.id}')] for v in vendors[:8]]
            navigation = []
            if page:
                navigation.append(button('Previous', f'list:{topic.id}:{kind}:{page - 1}'))
            if len(vendors) > 8:
                navigation.append(button('Next', f'list:{topic.id}:{kind}:{page + 1}'))
            if navigation:
                rows.append(navigation)
            rows.append([button('Back', f'admin:{topic.id}')])
            send(uid, f'{topic.name}: {kind} vendors', rows)
        elif action in {'view', 'decide', 'details'}:
            vendor = db.session.get(BSTVendor, int(parts[1]))
            if vendor is None:
                raise bst.BSTError('Application not found.')
            bst.require_manager(vendor.topic, uid)
            if action == 'details':
                for title, data in [('Latest application', vendor.draft), ('Approved profile', vendor.approved)]:
                    if data:
                        for field, label in bst.FIELDS.items():
                            send(uid, f'{title}: {label}\n{data.get(field, "Not provided")}')
                admin_vendor_card(uid, vendor)
            elif action == 'view':
                admin_vendor_card(uid, vendor)
            elif parts[2] == 'approve':
                bst.decide(vendor, 'approve', int(parts[3]), uid=uid)
                bst.conversation(uid, {})
                admin_vendor_card(uid, vendor)
            else:
                if parts[2] not in {'deny', 'changes', 'revoke', 'restore', 'suspend', 'reinstate'}:
                    raise bst.BSTError('Unknown decision.')
                bst.conversation(uid, {'mode': 'decision', 'vendor_id': vendor.id, 'action': parts[2], 'version': int(parts[3])})
                send(uid, 'Enter the reason to share with the applicant:', [[button('Cancel', f'view:{vendor.id}')]])
        elif action == 'mode':
            topic = admin_topic(uid, parts[1], 'topics')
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
            send(uid, 'Enter the Telegram user ID followed by the permissions to grant: topics, sellers, or both. '
                 'Enter the user ID alone to revoke the grant.',
                 [[button('Cancel', f'admin:{topic.id}')]])
        elif action == 'create':
            topic = admin_topic(uid, parts[1], 'sellers')
            bst.conversation(uid, {'mode': 'create', 'topic_id': topic.id, 'data': {}, 'field': 'telegram_user_id'})
            send(uid, 'Enter the vendor’s numeric Telegram user ID:', [[button('Cancel', f'admin:{topic.id}')]])
        elif action == 'preapprove':
            topic = admin_topic(uid, parts[1], 'sellers')
            state = bst.conversation(uid)
            if state.get('mode') != 'create_preview' or state.get('topic_id') != topic.id:
                raise bst.BSTError('This vendor draft expired. Start again.')
            data = state['data']
            vendor = bst.preapprove(topic, data['telegram_user_id'], data, uid=uid)
            bst.conversation(uid, {})
            admin_vendor_card(uid, vendor)
        elif action in {'link', 'post', 'pin'}:
            topic = admin_topic(uid, parts[1], 'topics')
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
                    + '\n'.join(enabled), message_thread_id=topic.thread_id,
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
