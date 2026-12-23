"""Keyboard-driven Telegram editor for a new Public Result or an update."""

from datetime import datetime, timedelta

from werkzeug.datastructures import FileStorage

from . import db
from .models import PublicResult, Tag, TelegramInteraction, User
from .notifications import (
    download_telegram_photo, edit_telegram_ephemeral_message, edit_telegram_message,
    normalize_telegram_thread_id, send_telegram_interactive_message, telegram_private_destination,
)
from .public_results_bot import public_result_tag_page, public_results_by_title_page, public_results_for_tag_page
from .result_attachments import active_attachments, certificate_report_context, discard_failed_uploads
from .service_urls import public_url
from .storage import StorageConfigurationError, StorageUploadError, get_storage_settings
from .telegram_client import TelegramFailure
from .telegram_coa_drafts import (
    DraftError, certificate_list, check_ready, create_draft, discard, draft_runs, publish,
    published_target, set_replacement, stage_upload,
)
from .telegram_interactions import find_interaction, queue_message_cleanup
from .telegram_response_workflows import track_interaction
from .telegram_responses import enqueue_response
from .telegram_result_review import PENDING_COA_TITLE, _config, _review_location


EDITOR = 'coa_editor'
EDITOR_SECONDS = 7 * 86400
STATUS_LABELS = {
    'queued': 'Queued', 'analyzing': 'Analyzing', 'needs_review': 'Findings ready',
    'failed': 'Analysis failed', 'superseded': 'Analysis unavailable',
}
EDITABLE_FINDINGS = {'fill', 'create'}


def button(label, action, *args):
    return {'text': label[:64], 'callback_data': ':'.join(['ce', action, *map(str, args)])}


def entry_keyboard():
    return {'inline_keyboard': [[button('New result', 'new'), button('Update existing result', 'pick')]]}


def _page_buttons(action, page, total, *args):
    buttons = []
    if page > 1:
        buttons.append(button('Previous', action, *args, page - 1))
    if page < total:
        buttons.append(button('Next', action, *args, page + 1))
    return [buttons] if buttons else []


def _picker(context):
    view = context['view']
    if view == 'browse':
        tags, page, total = public_result_tag_page(context.get('page', 1))
        rows = [[button(tag.name, 'tag_page', tag.id, 1)] for tag in tags]
        rows += _page_buttons('browse', page, total)
        if context.get('input') == 'search':
            return 'Send the title or part of it to search.', [[button('Back to tags', 'browse', 1)]]
        return 'Choose a tag or search for a Public Result by title.', rows + [[button('Search by title', 'search')]]
    if view == 'tag':
        tag, results, page, total = public_results_for_tag_page(context['tag'], context['page'])
        label = f'Public Results · {tag.name}' if tag else 'This tag is no longer available.'
        paging = _page_buttons('tag_page', page, total, context['tag'])
    else:
        results, page, total = public_results_by_title_page(context['search'], context['page'])
        label = f'Public Results matching “{context["search"]}”'
        paging = _page_buttons('search_page', page, total)
    rows = [[button(result.title, 'choose', result.id)] for result in results]
    if not results:
        label += '\nNo matching results.'
    return label, rows + paging + [[button('Tags', 'browse', 1), button('Search by title', 'search')]]


def _finding_rows(run, selected, page, attachment_id):
    findings = list(run.findings) if run and run.status == 'needs_review' else []
    findings.sort(key=lambda item: item.id)
    page_size = 7
    total = max(1, (len(findings) + page_size - 1) // page_size)
    page = min(max(1, page), total)
    rows = []
    for item in findings[(page - 1) * page_size:page * page_size]:
        chosen = item.id in selected
        label = f'{item.canonical_type or item.source_label}: {item.reported_value}'
        if item.proposed_action in EDITABLE_FINDINGS:
            rows.append([button(('✓ ' if chosen else '○ ') + label, 'finding', item.id, int(not chosen)),
                         button('Evidence', 'evidence', item.id)])
        else:
            rows.append([button(label, 'evidence', item.id)])
    return rows + _page_buttons('report', page, total, attachment_id)


def _view(context, draft, user):
    view = context.get('view', 'card')
    if draft is None:
        return _picker(context)
    state = draft.review_state_json
    status = draft.publication_status
    if status in {'published', 'merged'}:
        link = public_url('main.public_result_detail', result_id=state['published_id'])
        return 'Public Result published.', [[{'text': 'View Public Result', 'url': link}]] if link else []
    if status == 'unpublished':
        return 'Public Result unpublished.', []
    if status in {'discarded', 'rejected'}:
        return ('Draft discarded.' if status == 'discarded' else 'Draft rejected.'), []
    review = context.get('review', False)
    if status == 'coa_review' and not review:
        return 'Draft sent for administrator review.', []
    back = [button('Back to result', 'card')]
    target = published_target(draft)
    existing = certificate_list(target)
    files = active_attachments(draft)
    runs = draft_runs(draft)
    if view == 'tags':
        selected = {tag.id for tag in draft.tags}
        page = context['page']
        query = Tag.query.filter(
            Tag.merged_into_id.is_(None), Tag.hidden_from_bots.is_(False),
            db.or_(Tag.is_active.is_(True), Tag.id.in_(selected)),
        ).order_by(Tag.name, Tag.id)
        total = max(1, (query.count() + 9) // 10)
        page = min(max(1, page), total)
        rows = [[button(('✓ ' if tag.id in selected else '○ ') + tag.name, 'tag_set', tag.id, int(tag.id not in selected))]
                for tag in query.offset((page - 1) * 10).limit(10)]
        return 'Edit tags', rows + _page_buttons('tags', page, total) + [back]
    if view == 'replace':
        incoming = context['file']
        rows = [[button('Append as new certificate', 'replace_set', incoming, -1)]]
        rows += [[button(label, 'replace_set', incoming, item_id)] for item_id, label, _ in existing]
        return 'Which existing certificate should this upload replace?', rows + [back]
    if view == 'discard':
        return 'Discard this draft and its uploads?', [[button('Discard draft', 'discard_confirm')], back]
    if view == 'reject':
        return 'Reject this submission?', [[button('Reject submission', 'reject_confirm')], back]
    if view == 'report':
        attachment_id = context['file']
        if context.get('existing'):
            label = next((label for item_id, label, _ in existing if item_id == attachment_id), 'Certificate')
            values = certificate_report_context(target)['certificate_findings'].get(attachment_id, {}) if target else {}
            lines = [label] + [f'{key}: {value}' for key, value in values.items()]
            return '\n'.join(lines) if values else f'{label}\nNo reviewed findings.', [back]
        item = next((item for item in files if item.id == attachment_id), None)
        if item is None:
            raise DraftError('This certificate is no longer in the draft.')
        run = runs.get(item.id)
        if item_id := context.get('evidence'):
            finding = next((row for row in run.findings if row.id == item_id), None) if run else None
            if finding:
                lines = [item.label, f'{finding.canonical_type or finding.source_label}: {finding.reported_value}']
                if finding.page_number:
                    lines.append(f'Page {finding.page_number}')
                lines.append(finding.evidence_text or 'No evidence text was returned.')
                if finding.proposed_action not in EDITABLE_FINDINGS:
                    lines.append('This finding needs manual interpretation.')
                return '\n'.join(lines), [[button('Back to findings', 'report', item.id, context['page'])], back]
        selected = state['selected'].get(str(run.id), []) if run else []
        label = STATUS_LABELS.get(run.status, 'Waiting for analysis') if run else 'Analysis unavailable'
        rows = _finding_rows(run, selected, context['page'], item.id)
        url = public_url('main.serve_result_attachment', attachment_id=item.id)
        if url:
            rows.append([{'text': 'Open certificate', 'url': url}])
        if user.is_admin and existing:
            rows.append([button('Choose replacement', 'replace', item.id)])
        if not review:
            rows.append([button('Remove upload', 'remove', item.id)])
        lines = [item.label, label]
        if run and run.status in {'failed', 'superseded'} and run.error_message:
            lines.append(run.error_message)
        return '\n'.join(lines), rows + [back]

    tags = ', '.join(tag.name for tag in draft.tags if not tag.hidden_from_bots)
    title = draft.title if draft.title != PENDING_COA_TITLE else 'New Public Result'
    lines = [title, f'Tags: {tags or "None"}']
    rows = []
    if target and target.item_results:
        values = ' · '.join(f'{item.get("name", "")}: {item.get("result", "")}' for item in target.item_results)
        lines.append('Result findings: ' + values[:650])
    if existing:
        lines += ['', 'Published certificates']
        reviewed = certificate_report_context(target)['certificate_findings']
        for item_id, label, _ in existing:
            lines.append(f'• {label[:85]} · {len(reviewed.get(item_id, {}))} reviewed findings')
            rows.append([button(label, 'existing', item_id)])
    if files:
        lines += ['', 'Draft certificates']
        existing_labels = {item_id: label for item_id, label, _ in existing}
        for item in files:
            run = runs.get(item.id)
            status_label = STATUS_LABELS.get(run.status, 'Analysis unavailable') if run else 'Analysis unavailable'
            if run and run.status == 'needs_review':
                status_label = f'Findings ready · {len(state["selected"].get(str(run.id), []))} selected'
            replacement = state['replacements'].get(str(item.id))
            line = f'• {item.label[:85]} · {status_label}'
            if replacement in existing_labels:
                line += f' · replaces {existing_labels[replacement][:85]}'
            lines.append(line)
            rows.append([button(f'{item.label[:42]} · {status_label}', 'report', item.id, 1)])
    if context.get('input') == 'upload':
        lines += ['', 'Send a PDF or image for this draft.']
    elif context.get('input') == 'name':
        lines += ['', 'Send the result name.']
    if context.get('input'):
        lines.append('Use an ephemeral message in this topic.' if context['ephemeral'] else 'Reply to this card.')
        return '\n'.join(lines), [back]
    actions = [button('Edit tags', 'tags', 1)]
    if state['target_id'] is None:
        actions.append(button('Set name', 'name'))
    if not review:
        actions.append(button('Add certificate', 'upload'))
    rows.append(actions)
    if review:
        rows.append([button('Approve & publish', 'approve'), button('Reject', 'reject')])
    else:
        publish_label = 'Publish update' if state['target_id'] else 'Publish'
        rows.append([button(publish_label, 'publish') if user.is_admin else button('Send for review', 'send')])
        rows.append([button('Discard draft', 'discard')])
    return '\n'.join(lines), rows


def _edit(interaction, context, draft, user, *, notice=None, queued=False):
    body, rows = _view(context, draft, user)
    if notice:
        body = notice + '\n\n' + body
    body = body[:3900]
    keyboard = {'inline_keyboard': rows}
    if queued:
        method = 'editEphemeralMessageText' if interaction.is_ephemeral else 'editMessageText'
        payload = {'chat_id': interaction.chat_id, 'text': body, 'reply_markup': keyboard}
        if interaction.is_ephemeral:
            payload.update(receiver_user_id=int(interaction.telegram_user_id), ephemeral_message_id=int(interaction.bot_message_id))
        else:
            payload['message_id'] = int(interaction.bot_message_id)
        return enqueue_response(method, payload, continuation={'kind': 'interaction_edit', 'id': interaction.id})
    if interaction.is_ephemeral:
        return edit_telegram_ephemeral_message(interaction.chat_id, interaction.telegram_user_id,
                                               interaction.bot_message_id, body, keyboard, interaction=interaction)
    return edit_telegram_message(interaction.chat_id, interaction.bot_message_id, body, keyboard, interaction=interaction)


def _thread(value):
    thread = normalize_telegram_thread_id(value)
    return str(thread) if thread is not None else None


def _scope_allowed(interaction, chat_type):
    from .routes import _builtin_submitcoa_scope_allowed

    return _builtin_submitcoa_scope_allowed(interaction.chat_id, chat_type, interaction.thread_id)


def _active(interaction):
    return bool(interaction and interaction.closed_at is None and interaction.expires_at > datetime.utcnow())


def _lock_interaction(interaction):
    return db.session.get(TelegramInteraction, interaction.id, with_for_update=True, populate_existing=True)


def _get_draft(context, *, lock=True):
    draft = db.session.get(PublicResult, context.get('draft'), with_for_update=lock, populate_existing=lock) if context.get('draft') else None
    if draft and draft.submission_platform != PublicResult.TELEGRAM_DRAFT:
        raise DraftError('This draft is no longer available.')
    return draft


def _can_edit(draft, context, user):
    if user is None or not user.is_active:
        return False
    if context.get('review'):
        return user.is_admin and draft is not None and draft.publication_status == 'coa_review'
    return draft is None or (draft.created_by == user.id and draft.publication_status == 'draft')


def _show(interaction, context, draft, user, *, notice=None):
    interaction.context_json = context
    interaction.expires_at = datetime.utcnow() + timedelta(seconds=EDITOR_SECONDS)
    if draft and not context.get('review') and draft.publication_status == 'draft':
        draft.updated_at = datetime.utcnow()
    return _edit(interaction, context, draft, user, notice=notice)


def _cleanup_submission(draft):
    context = draft.review_state_json
    interaction = db.session.get(TelegramInteraction, context['editor'])
    if interaction and draft.submission_message_id:
        queue_message_cleanup(interaction.chat_id, draft.submission_message_id, commit=False)


def _send_for_review(draft):
    check_ready(draft)
    chat, thread = _review_location(draft)
    destinations = [(chat, thread)] if chat else []
    configured = str(_config('telegram_coa_review_chat_id')).strip().lower()
    if chat and chat.isdigit() and configured in {'', 'none', 'null'}:
        # A private submission with no review destination must reach linked admins.
        destinations = [(destination, None) for admin in User.query.filter_by(is_admin=True, is_active=True)
                        if (destination := telegram_private_destination(admin))]
    if not destinations:
        raise DraftError('No Telegram review destination is available. Ask a GTM admin to configure one.')
    draft.publication_status = 'coa_review'
    sent = False
    for destination, review_thread in destinations:
        payload = {'chat_id': destination, 'text': 'Public Result draft ready for review.',
                   'reply_markup': {'inline_keyboard': [[button('Review draft', 'review', draft.id)]]}}
        if review_thread is not None:
            payload['message_thread_id'] = review_thread
        sent |= enqueue_response('sendMessage', payload, continuation={'kind': 'coa_editor_review', 'draft': draft.id})
    if not sent:
        raise DraftError('Telegram review delivery is unavailable. Try again shortly.')


def record_review_notice(draft_id, chat_id, thread, message_id):
    draft = db.session.get(PublicResult, draft_id, with_for_update=True, populate_existing=True)
    if draft and draft.publication_status == 'coa_review':
        state = dict(draft.review_state_json)
        notices = [*state.get('review_notices', []), [chat_id, _thread(thread), message_id]]
        draft.review_state_json = dict(state, review_notices=notices)


def _finish_notices(draft):
    for chat_id, _, message_id in draft.review_state_json.get('review_notices', []):
        queue_message_cleanup(chat_id, message_id, commit=False)


def _open_card(chat_id, thread, sender, ephemeral, context, user, callback_id, *, entry=None):
    existing = TelegramInteraction.query.filter_by(
        kind=EDITOR, chat_id=chat_id, thread_id=thread, telegram_user_id=sender, closed_at=None,
    ).filter(TelegramInteraction.expires_at > datetime.utcnow())
    if context.get('draft'):
        existing = existing.filter(TelegramInteraction.context_json['draft'].as_integer() == context['draft'])
    elif entry:
        existing = existing.filter(TelegramInteraction.context_json['entry'].as_integer() == entry.id)
    if existing.first() is not None:
        return True, 'Use the result card already open in this chat.'
    workflow = {
        'kind': EDITOR, 'chat': chat_id, 'thread': thread, 'user': sender, 'ephemeral': ephemeral, 'context': context,
        'command': entry.command_message_id if entry else None, 'timeout': EDITOR_SECONDS,
        'actor': user.id,
    }
    if context['view'] == 'new':
        body, rows = 'Opening a new Public Result…', []
    else:
        body, rows = _view(context, _get_draft(context, lock=False), user)
    try:
        message_id = send_telegram_interactive_message(
            chat_id, body, thread, {'inline_keyboard': rows}, receiver_user_id=sender if ephemeral else None,
            continuation=workflow, report_deferral=True, ephemeral_callback_id=callback_id,
        )
    except TelegramFailure as exc:
        if exc.code not in {'deferred', 'uncertain'}:
            raise
        if entry and exc.code == 'deferred':
            entry.context_json = {'opening_until': (datetime.utcnow() + timedelta(minutes=15)).isoformat()}
        return True, ('Telegram is opening the result card.' if exc.code == 'deferred'
                      else 'Telegram could not confirm the card. Try again if it does not appear.')
    if not message_id:
        return True, 'Telegram could not open the private card here. Try again or use /submitcoa in the bot chat.'
    finish_opening(workflow, chat_id, message_id, queued=False)
    return True, None


def finish_opening(workflow, chat_id, message_id, *, queued):
    context = dict(workflow['context'])
    entry = db.session.get(TelegramInteraction, context.get('entry')) if context.get('entry') else None
    if entry:
        entry.context_json = {}
        entry.closed_at = datetime.utcnow()
        queue_message_cleanup(entry.chat_id, entry.bot_message_id, commit=False)
    interaction = track_interaction(workflow, chat_id, message_id)
    if context['view'] == 'new':
        user = db.session.get(User, workflow['actor'])
        draft = create_draft(user, interaction)
        context.update(draft=draft.id, view='card')
        _edit(interaction, context, draft, user, queued=queued)
    interaction.context_json = context


def _open_review(user, callback, action_id):
    if user is None or not user.is_active or not user.is_admin:
        return True, 'GTM administrator permission is required.'
    message = callback['message']
    chat = str(message['chat']['id'])
    thread = _thread(message.get('message_thread_id'))
    draft = db.session.get(PublicResult, action_id, with_for_update=True)
    if (not draft or draft.submission_platform != PublicResult.TELEGRAM_DRAFT
            or draft.publication_status != 'coa_review'
            or [chat, thread, str(message.get('message_id'))] not in draft.review_state_json.get('review_notices', [])):
        return True, 'This review is no longer available.'
    ephemeral = message['chat']['type'] != 'private'
    sender = str(callback['from']['id'])
    return _open_card(chat, thread, sender, ephemeral, {
        'view': 'card', 'draft': draft.id, 'ephemeral': ephemeral, 'review': True,
    }, user, callback.get('id'))


def _return_to_owner(draft):
    editor_id = draft.review_state_json.get('editor')
    owner_card = db.session.get(TelegramInteraction, editor_id) if editor_id else None
    if _active(owner_card):
        creator = db.session.get(User, draft.created_by)
        _edit(owner_card, owner_card.context_json, draft, creator, queued=True)


def _arm_input(interaction, context, field):
    # Group input can be sent as a standalone ephemeral message, so only one
    # editor for this user and topic may be waiting for a message at a time.
    if interaction.is_ephemeral:
        others = TelegramInteraction.query.filter_by(
            kind=EDITOR, chat_id=interaction.chat_id, thread_id=interaction.thread_id,
            telegram_user_id=interaction.telegram_user_id, is_ephemeral=True, closed_at=None,
        ).filter(TelegramInteraction.id != interaction.id, TelegramInteraction.expires_at > datetime.utcnow()).all()
        if any((other.context_json or {}).get('input') for other in others):
            raise DraftError('Finish or go back from the input on your other result card first.')
    context['input'] = field
    context['input_revision'] = context.get('input_revision', 0) + 1


def _clear_input(interaction, context):
    context.pop('input', None)
    if prompt := context.pop('input_prompt', None):
        queue_message_cleanup(interaction.chat_id, prompt, commit=False, receiver_user_id=interaction.telegram_user_id)


def _prompt_for_group_input(interaction, context):
    instructions = {'name': 'Reply privately with the result name.', 'search': 'Reply privately with a title to search.',
                    'upload': 'Reply privately with the PDF or image.'}
    workflow = {'kind': 'coa_editor_input', 'editor': interaction.id, 'revision': context['input_revision'],
                'user': interaction.telegram_user_id}
    try:
        message_id = send_telegram_interactive_message(
            interaction.chat_id, instructions[context['input']], interaction.thread_id,
            {'force_reply': True, 'selective': True}, receiver_user_id=interaction.telegram_user_id,
            continuation=workflow,
        )
    except TelegramFailure as exc:
        if exc.code not in {'deferred', 'uncertain'}:
            raise
        return
    if message_id:
        interaction.context_json = dict(context, input_prompt=message_id)


def record_input_prompt(workflow, chat_id, message_id):
    interaction = db.session.get(TelegramInteraction, workflow['editor'], with_for_update=True, populate_existing=True)
    context = (interaction.context_json or {}) if interaction else {}
    if _active(interaction) and context.get('input') and context.get('input_revision') == workflow['revision']:
        interaction.context_json = dict(context, input_prompt=message_id)
    else:
        queue_message_cleanup(chat_id, message_id, commit=False, receiver_user_id=workflow['user'])


def _find_draft_finding(draft, finding_id):
    for attachment_id, run in draft_runs(draft).items():
        if run.status == 'needs_review':
            finding = next((item for item in run.findings if item.id == finding_id), None)
            if finding:
                return attachment_id, run, finding
    raise DraftError('This finding is no longer available.')


def _navigate(interaction, context, action, args, user):
    _clear_input(interaction, context)
    draft = _get_draft(context)
    if not _can_edit(draft, context, user):
        if draft:
            _show(interaction, dict(context, view='card'), draft, user)
        return 'This result card is no longer editable.'
    if draft is None:
        if action == 'browse':
            context.update(view='browse', page=args[0])
        elif action == 'tag_page':
            context.update(view='tag', tag=args[0], page=args[1])
        elif action == 'search':
            context.update(view='browse')
            _arm_input(interaction, context, 'search')
        elif action == 'search_page' and context.get('search'):
            context.update(view='search', page=args[0])
        elif action in {'new', 'choose'}:
            draft = create_draft(user, interaction, args[0] if action == 'choose' else None)
            context.update(view='card', draft=draft.id)
        else:
            raise DraftError('Open the result from the picker first.')
    elif action == 'card':
        context['view'] = 'card'
    elif action in {'upload', 'name'}:
        if (action == 'upload' and context.get('review')
                or action == 'name' and draft.review_state_json['target_id'] is not None):
            raise DraftError('This action is unavailable on this card.')
        context['view'] = 'card'
        _arm_input(interaction, context, action)
    elif action == 'tags':
        context.update(view='tags', page=args[0])
    elif action == 'tag_set' and context.get('view') == 'tags':
        tag = Tag.query.filter_by(id=args[0], merged_into_id=None, hidden_from_bots=False).first()
        if not tag:
            raise DraftError('This tag is no longer available.')
        if args[1] and tag not in draft.tags and tag.is_active:
            draft.tags.append(tag)
        elif not args[1] and tag in draft.tags:
            draft.tags.remove(tag)
    elif action in {'report', 'existing'}:
        context.update(view='report', file=args[0], existing=action == 'existing',
                       page=args[1] if action == 'report' else 1, evidence=None)
    elif action in {'finding', 'evidence'} and context.get('view') == 'report' and not context.get('existing'):
        attachment_id, run, finding = _find_draft_finding(draft, args[0])
        if attachment_id != context.get('file'):
            raise DraftError('Reopen this certificate to view its current findings.')
        if action == 'evidence':
            context['evidence'] = finding.id
        elif finding.proposed_action in EDITABLE_FINDINGS:
            state = dict(draft.review_state_json)
            decisions = dict(state['selected'])
            selected = set(decisions.get(str(run.id), []))
            if args[1]:
                selected.add(finding.id)
            else:
                selected.discard(finding.id)
            decisions[str(run.id)] = sorted(selected)
            draft.review_state_json = dict(state, selected=decisions)
    elif action == 'replace' and user.is_admin:
        context.update(view='replace', file=args[0])
    elif action == 'replace_set' and user.is_admin and context.get('view') == 'replace' and context.get('file') == args[0]:
        set_replacement(draft, args[0], args[1] if args[1] >= 0 else None)
        context['view'] = 'card'
    elif action == 'remove' and not context.get('review'):
        _remove_upload(draft, args[0])
        context['view'] = 'card'
    elif action in {'publish', 'approve'} and user.is_admin and (action == 'approve') == bool(context.get('review')):
        publish(draft, user)
        _finish_notices(draft)
        _cleanup_submission(draft)
        if context.get('review'):
            _return_to_owner(draft)
    elif action == 'send' and not context.get('review') and not user.is_admin:
        _send_for_review(draft)
    elif (action == 'discard' and not context.get('review')) or (action == 'reject' and context.get('review')):
        context['view'] = action
    elif action == 'discard_confirm' and context.get('view') == 'discard':
        discard(draft)
        _cleanup_submission(draft)
    elif action == 'reject_confirm' and context.get('view') == 'reject' and context.get('review'):
        discard(draft, user)
        _finish_notices(draft)
        _cleanup_submission(draft)
        _return_to_owner(draft)
    else:
        raise DraftError('This action is no longer available.')
    _show(interaction, context, draft, user)
    if interaction.is_ephemeral and context.get('input'):
        _prompt_for_group_input(interaction, context)
    return None


def _remove_upload(draft, attachment_id):
    from .result_attachments import remove_attachment

    item = next((item for item in active_attachments(draft) if item.id == attachment_id), None)
    if not item:
        raise DraftError('This certificate is no longer in the draft.')
    run = draft_runs(draft).get(item.id)
    if run and run.status in {'queued', 'needs_review'}:
        run.status = 'superseded'
        run.completed_at = datetime.utcnow()
    set_replacement(draft, item.id, None)
    remove_attachment(item)


def handle_callback(user, callback):
    message = callback.get('message') or {}
    chat = message.get('chat') or {}
    chat_id = str(chat.get('id') or '')
    chat_type = chat.get('type')
    thread = _thread(message.get('message_thread_id'))
    sender = str((callback.get('from') or {}).get('id') or '')
    ephemeral = bool(message.get('ephemeral_message_id'))
    message_id = message.get('ephemeral_message_id') or message.get('message_id')
    _, action, *raw_args = (callback.get('data') or '').split(':')
    args = [int(arg) for arg in raw_args]
    if not user or not user.is_active or not sender or not message_id:
        return True, 'Link your active GTM account to use this card.'
    try:
        if action == 'review':
            return _open_review(user, callback, args[0])
        interaction = find_interaction(EDITOR, chat_id, message_id, ephemeral, sender if ephemeral else None)
        if interaction is None and action in {'new', 'pick'} and not ephemeral:
            return _enter_editor(user, sender, chat_id, chat_type, thread, message_id, action, callback.get('id'))
        if not _active(interaction):
            return True, 'This result card has expired. Send /submitcoa again.'
        interaction = _lock_interaction(interaction)
        context = dict(interaction.context_json or {})
        if not _active(interaction) or interaction.telegram_user_id != sender or interaction.thread_id != thread:
            return True, 'This result card belongs to a different user or topic.'
        if not context.get('review') and not _scope_allowed(interaction, chat_type):
            return True, 'COA submissions are unavailable in this topic.'
        return True, _navigate(interaction, context, action, args, user)
    except (DraftError, IndexError) as exc:
        db.session.rollback()
        return True, str(exc) if isinstance(exc, DraftError) else 'Invalid result card action.'


def _enter_editor(user, sender, chat_id, chat_type, thread, message_id, action, callback_id):
    entry = find_interaction('coa_prompt', chat_id, message_id)
    if not _active(entry):
        return True, 'This prompt has expired. Send /submitcoa again.'
    entry = _lock_interaction(entry)
    if not _active(entry) or entry.telegram_user_id != sender or entry.thread_id != thread:
        return True, 'This prompt belongs to a different user or topic.'
    if not _scope_allowed(entry, chat_type):
        return True, 'COA submissions are unavailable in this topic.'
    if entry.next_attempt_at and entry.next_attempt_at > datetime.utcnow():
        return True, 'A quick submission is already being processed from this prompt.'
    if chat_type == 'private':
        entry.kind = EDITOR
        entry.expires_at = datetime.utcnow() + timedelta(seconds=EDITOR_SECONDS)
        context = {'view': 'browse', 'ephemeral': False}
        return True, _navigate(entry, context, 'new' if action == 'new' else 'browse', [1], user)
    if chat_type not in {'group', 'supergroup'}:
        return True, 'Open the draft editor in a group topic or in the bot chat.'
    opening_until = (entry.context_json or {}).get('opening_until')
    if opening_until and datetime.fromisoformat(opening_until) > datetime.utcnow():
        return True, 'Telegram is opening the result card.'
    return _open_card(chat_id, thread, sender, True, {
        'view': 'new' if action == 'new' else 'browse', 'entry': entry.id, 'ephemeral': True,
    }, user, callback_id, entry=entry)


def _input_interaction(message, sender, chat, thread):
    reply = message.get('reply_to_message') or {}
    ephemeral_reply = reply.get('ephemeral_message_id')
    if ephemeral_reply:
        editor = TelegramInteraction.query.filter_by(
            kind=EDITOR, chat_id=chat, thread_id=thread, telegram_user_id=sender, is_ephemeral=True, closed_at=None,
        ).filter(TelegramInteraction.context_json['input_prompt'].as_string() == str(ephemeral_reply)).first()
        return editor or find_interaction(EDITOR, chat, ephemeral_reply, True, sender)
    if reply.get('message_id'):
        return find_interaction(EDITOR, chat, reply['message_id'])
    if message.get('ephemeral_message_id'):
        editors = TelegramInteraction.query.filter_by(
            kind=EDITOR, chat_id=chat, thread_id=thread, telegram_user_id=sender, is_ephemeral=True, closed_at=None,
        ).filter(TelegramInteraction.expires_at > datetime.utcnow()).all()
        armed = [editor for editor in editors if (editor.context_json or {}).get('input')]
        return armed[0] if len(armed) == 1 else None
    return None


def handle_input(user, message):
    chat = message['chat']
    chat_id = str(chat['id'])
    thread = _thread(message.get('message_thread_id'))
    sender = str((message.get('from') or {}).get('id') or '')
    interaction = _input_interaction(message, sender, chat_id, thread)
    if interaction is None:
        return False
    interaction = _lock_interaction(interaction)
    context = dict(interaction.context_json or {})
    if (not _active(interaction) or interaction.telegram_user_id != sender or interaction.thread_id != thread
            or (interaction.is_ephemeral and not message.get('ephemeral_message_id'))
            or (not context.get('review') and not _scope_allowed(interaction, chat['type']))):
        return True
    field = context.get('input')
    draft = _get_draft(context)
    if not field or not _can_edit(draft, context, user):
        return True
    uploaded_keys = []
    try:
        if field == 'upload':
            _upload(draft, message, user, uploaded_keys)
        elif field == 'name':
            title = (message.get('text') or '').strip()
            if not title or len(title) > 200 or title == PENDING_COA_TITLE:
                raise DraftError('Send a result name up to 200 characters.')
            draft.title = title
        elif field == 'search':
            search = (message.get('text') or '').strip()
            if not search or len(search) > 200:
                raise DraftError('Send a title or part of one, up to 200 characters.')
            context.update(view='search', search=search, page=1)
        _clear_input(interaction, context)
        _show(interaction, context, draft, user)
        db.session.commit()
    except Exception as exc:
        db.session.rollback()
        if uploaded_keys:
            discard_failed_uploads(uploaded_keys)
        if not isinstance(exc, (DraftError, StorageConfigurationError, StorageUploadError, PermissionError)):
            raise
        _edit(interaction, interaction.context_json, draft, user, notice=str(exc))
    return True


def _upload(draft, message, user, uploaded_keys):
    document = message.get('document') or {}
    photos = message.get('photo') or []
    attachment = document or (photos[-1] if photos else {})
    if not attachment.get('file_id'):
        raise DraftError('Send a PDF or image to add a certificate.')
    max_bytes = int(get_storage_settings()['max_upload_size_mb'] * 1024 * 1024)
    upload = download_telegram_photo(attachment['file_id'], max_bytes=max_bytes, report_unavailable=True)
    if upload is None:
        raise DraftError('The COA could not be downloaded or exceeds the upload limit.')
    filename = str(document.get('file_name') or upload.filename or 'telegram-coa')
    try:
        stage_upload(draft, FileStorage(stream=upload, filename=filename), user, uploaded_keys)
    finally:
        upload.close()


def refresh_for_analysis(run):
    draft = run.public_result
    if not draft or draft.submission_platform != PublicResult.TELEGRAM_DRAFT or draft.publication_status != 'draft':
        return
    interaction = db.session.get(TelegramInteraction, draft.review_state_json['editor'], with_for_update=True)
    if _active(interaction):
        context = interaction.context_json or {}
        showing_report = (context.get('view') == 'report' and not context.get('existing')
                          and context.get('file') == run.attachment_id)
        if not context.get('input') and (context.get('view') == 'card' or showing_report):
            creator = db.session.get(User, draft.created_by)
            _edit(interaction, context, draft, creator, queued=True)
            db.session.commit()
