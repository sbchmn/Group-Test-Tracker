"""Private staging and atomic publication for Telegram Public Result drafts."""

from datetime import datetime, timedelta

from . import db
from .models import PublicResult, ResultAnalysisRun, public_result_tags
from .result_analysis.service import apply_certificate_findings, enqueue_analysis
from .result_attachments import MAX_ATTACHMENTS, active_attachments, add_attachment, add_attachment_batch, remove_attachment
from .telegram_result_review import PENDING_COA_TITLE


ACTIVE_RUNS = {'queued', 'analyzing'}


class DraftError(ValueError):
    pass


def published_target(draft, *, lock=False):
    target_id = (draft.review_state_json or {}).get('target_id')
    if target_id is None:
        return None
    target = db.session.get(PublicResult, target_id, with_for_update=lock, populate_existing=lock)
    return target if target and target.publication_status == 'published' else None


def certificate_list(result, *, lock=False):
    if result is None:
        return []
    files = [(item.id, item.label, item) for item in active_attachments(result, lock=lock)]
    if result.results_image_key and not any(item.storage_key == result.results_image_key for _, _, item in files):
        files.insert(0, (0, 'Original certificate', None))
    return files


def _version(result):
    tag_ids = db.session.scalars(db.select(public_result_tags.c.tag_id).where(
        public_result_tags.c.public_result_id == result.id,
    ).order_by(public_result_tags.c.tag_id).with_for_update()).all()
    return [
        result.updated_at.isoformat(), result.results_image_key,
        list(tag_ids),
        [[attachment_id, label, item.position if item else 0]
         for attachment_id, label, item in certificate_list(result, lock=True)],
    ]


def create_draft(user, interaction, target_id=None):
    target = None
    if target_id is not None:
        target = db.session.get(PublicResult, target_id, with_for_update=True)
        if target is None or target.publication_status != 'published':
            raise DraftError('This Public Result is no longer available.')
    draft = PublicResult(
        title=target.title if target else PENDING_COA_TITLE, created_by=user.id,
        item_results=[], publication_status='draft', submission_platform=PublicResult.TELEGRAM_DRAFT,
        submission_chat_id=interaction.chat_id, submission_thread_id=interaction.thread_id,
        submission_message_id=interaction.command_message_id,
        review_state_json={
            'target_id': target_id, 'base': _version(target) if target else None,
            'editor': interaction.id, 'selected': {}, 'replacements': {},
        },
    )
    if target:
        draft.tags = list(target.tags)
    db.session.add(draft)
    db.session.flush()
    return draft


def draft_runs(draft):
    files = active_attachments(draft)
    runs = ResultAnalysisRun.query.filter_by(public_result_id=draft.id).filter(
        ResultAnalysisRun.attachment_id.in_([item.id for item in files]),
    ).order_by(ResultAnalysisRun.id).all()
    return {run.attachment_id: run for run in runs}


def _check_duplicates(target, files, *, lock=False):
    published_digests = {item.sha256 for item in active_attachments(target, lock=lock) if item.sha256}
    if any(item.sha256 in published_digests for item in files if item.sha256):
        raise DraftError('This certificate is already included in the published result.')


def stage_upload(draft, upload, user, uploaded_keys):
    files = add_attachment_batch(draft, [upload], user.id)
    uploaded_keys.extend(item.storage_key for item in files)
    target = published_target(draft)
    if target:
        _check_duplicates(target, files)
    db.session.flush()
    for item in files:
        try:
            enqueue_analysis(draft, 'upload', requested_by_id=user.id, attachment=item, commit=False)
        except (PermissionError, ValueError) as exc:
            raise DraftError(str(exc)) from exc


def set_replacement(draft, incoming, existing):
    if incoming not in {item.id for item in active_attachments(draft)}:
        raise DraftError('This incoming certificate is no longer in the draft.')
    state = dict(draft.review_state_json)
    replacements = dict(state['replacements'])
    if existing is None:
        replacements.pop(str(incoming), None)
    else:
        if existing not in {file_id for file_id, _, _ in certificate_list(published_target(draft))}:
            raise DraftError('This existing certificate is no longer available.')
        if any(key != str(incoming) and value == existing for key, value in replacements.items()):
            raise DraftError('Another incoming certificate already replaces this file.')
        replacements[str(incoming)] = existing
    draft.review_state_json = dict(state, replacements=replacements)


def check_ready(draft):
    if draft.title == PENDING_COA_TITLE:
        raise DraftError('Set the result name first.')
    if not active_attachments(draft):
        raise DraftError('Add a certificate first.')
    if any(run.status in ACTIVE_RUNS for run in draft_runs(draft).values()):
        raise DraftError('Wait for the certificate analyses to finish.')
    target = published_target(draft, lock=True)
    state = draft.review_state_json
    if state['target_id'] is not None and (target is None or _version(target) != state['base']):
        raise DraftError('The published result changed. Open a new update to use its current version.')
    return target


def publish(draft, user):
    target = check_ready(draft)
    state = dict(draft.review_state_json)
    files = active_attachments(draft)
    runs = draft_runs(draft)
    if target:
        existing = {file_id: item for file_id, _, item in certificate_list(target, lock=True)}
        replacements = state['replacements']
        if (not set(replacements).issubset({str(item.id) for item in files})
                or not set(replacements.values()).issubset(existing)
                or len(set(replacements.values())) != len(replacements)):
            raise DraftError('Check which certificates this draft replaces.')
        if len(existing) + len(files) - len(replacements) > MAX_ATTACHMENTS:
            raise DraftError(f'A result can have up to {MAX_ATTACHMENTS} certificates. Choose a certificate to replace.')
        _check_duplicates(target, files, lock=True)
        if 0 in existing:
            existing[0] = add_attachment(target, target.results_image_key, 'Original certificate', None)
            db.session.flush()
        next_position = max((item.position for item in existing.values()), default=-1) + 1
        # Move only the new files and their runs. Existing report findings and legacy values stay on the result.
        for item in files:
            replace_id = replacements.get(str(item.id))
            old = existing.get(replace_id)
            item.public_result = target
            if old:
                if target.results_image_key == old.storage_key:
                    target.results_image_key = item.storage_key
                item.position = old.position
                remove_attachment(old)
            else:
                item.position = min(next_position, 99)
                next_position += 1
            run = runs.get(item.id)
            if run:
                run.public_result = target
        if not target.results_image_key:
            target.results_image_key = files[0].storage_key
        target.tags = list(draft.tags)
        target.updated_at = datetime.utcnow()
        draft.tags = []
        draft.results_image_key = None
        draft.publication_status = 'merged'
    else:
        target = draft
        target.publication_status = 'published'
        target.posted_at = datetime.utcnow()
    for run in runs.values():
        if run.status == 'needs_review':
            apply_certificate_findings(run, state['selected'].get(str(run.id), []), user.id)
    draft.review_state_json = {'published_id': target.id, 'reviewed_by': user.id, **{
        field: state[field] for field in ('editor', 'review_notices') if field in state
    }}
    return target


def discard(draft, actor=None):
    runs = draft_runs(draft)
    for item in active_attachments(draft):
        remove_attachment(item)
    for run in runs.values():
        if run.status in {'queued', 'needs_review'}:
            run.status = 'superseded'
            run.completed_at = datetime.utcnow()
    draft.results_image_key = None
    draft.tags = []
    draft.publication_status = 'rejected' if actor else 'discarded'
    state = draft.review_state_json
    draft.review_state_json = {
        **{field: state[field] for field in ('editor', 'review_notices') if field in state},
        'reviewed_by': actor.id if actor else None,
    }


def cleanup_expired_drafts(now):
    deadline = now - timedelta(days=7)
    drafts = PublicResult.query.filter_by(
        submission_platform=PublicResult.TELEGRAM_DRAFT, publication_status='draft',
    ).filter(PublicResult.updated_at < deadline).order_by(PublicResult.updated_at).limit(25).with_for_update().all()
    for draft in drafts:
        discard(draft)
    db.session.commit()
