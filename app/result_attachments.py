"""Storage and lifecycle for named certificates belonging to one result."""

from datetime import datetime
from hashlib import sha256

from flask import current_app
from sqlalchemy.exc import SQLAlchemyError
from sqlalchemy.orm import aliased

from . import db
from .models import GroupTest, PublicResult, ResultAnalysisFinding, ResultAnalysisRun, ResultAttachment, ResultFileDeletion
from .storage import StorageConfigurationError, StorageUploadError, delete_result_image, upload_result_image


MAX_ATTACHMENTS = 8
MAX_BATCH_BYTES = 20 * 1024 * 1024


def active_attachments(target, *, lock=False):
    filters = {'group_test_id' if isinstance(target, GroupTest) else 'public_result_id': target.id}
    query = ResultAttachment.query.filter_by(**filters, removed_at=None).order_by(
        ResultAttachment.position, ResultAttachment.id,
    )
    if lock:
        query = query.with_for_update().populate_existing()
    return query.all()


def certificate_report_context(target):
    files = active_attachments(target)
    return {'certificate_files': files, 'certificate_findings': _reviewed_findings(files)}


def public_certificate_contexts(results):
    files = (ResultAttachment.query.filter(
        ResultAttachment.public_result_id.in_([row.id for row in results]),
        ResultAttachment.group_test_id.is_(None), ResultAttachment.removed_at.is_(None),
    ).order_by(ResultAttachment.position, ResultAttachment.id).all())
    findings = _reviewed_findings(files)
    contexts = {row.id: {'certificate_files': [], 'certificate_findings': {}} for row in results}
    for file in files:
        context = contexts[file.public_result_id]
        context['certificate_files'].append(file)
        context['certificate_findings'][file.id] = findings.get(file.id, {})
    return contexts


def _reviewed_findings(files):
    findings = {}
    if files:
        rows = db.session.execute(db.select(ResultAnalysisRun.attachment_id, ResultAnalysisFinding)
                                  .join(ResultAnalysisRun.findings).join(ResultAnalysisRun.attachment).where(
            ResultAnalysisRun.attachment_id.in_([item.id for item in files]),
            db.or_(ResultAnalysisRun.public_result_id == ResultAttachment.public_result_id,
                   ResultAnalysisRun.group_test_id == ResultAttachment.group_test_id),
            ResultAnalysisRun.status == 'applied', ResultAnalysisFinding.review_decision == 'accepted',
            ResultAnalysisFinding.reviewed_value.isnot(None),
        ).order_by(ResultAnalysisRun.id.desc(), ResultAnalysisFinding.id))
        for attachment_id, finding in rows:
            label = finding.canonical_type or finding.source_label
            findings.setdefault(attachment_id, {}).setdefault(label, finding.reviewed_value)
    return findings


def add_attachment(target, storage_key, filename, uploader, *, size=None, digest=None):
    owner = {'group_test_id' if isinstance(target, GroupTest) else 'public_result_id': target.id}
    filename = str(filename or '').replace('\\', '/').rsplit('/', 1)[-1].strip()[:200]
    current = active_attachments(target)
    attachment = ResultAttachment(
        **owner, storage_key=storage_key, label=filename or 'Certificate', original_filename=filename or None,
        uploaded_by_id=uploader, size_bytes=size, sha256=digest,
        position=min(max((item.position for item in current), default=-1) + 1, 99),
    )
    db.session.add(attachment)
    if not target.results_image_key:
        target.results_image_key = storage_key
    return attachment


def add_attachment_batch(target, files, uploader):
    files = [file for file in files if file.filename]
    if not files:
        raise StorageUploadError('Choose one or more certificate files.')
    current = active_attachments(target)
    legacy_primary = target.results_image_key and not any(item.storage_key == target.results_image_key for item in current)
    if len(files) + len(current) + int(bool(legacy_primary)) > MAX_ATTACHMENTS:
        raise StorageUploadError(f'A result can have at most {MAX_ATTACHMENTS} certificates.')
    limit = min(MAX_BATCH_BYTES, current_app.config.get('MAX_CONTENT_LENGTH') or MAX_BATCH_BYTES)
    total = 0
    digests = {item.sha256 for item in current if item.sha256}
    validated = []
    for file in files:
        stream = file.stream
        stream.seek(0, 2)
        size = stream.tell()
        total += size
        if total > limit:
            raise StorageUploadError('The selected certificates exceed the combined upload limit.')
        stream.seek(0)
        digest = sha256(stream.read()).hexdigest()
        stream.seek(0)
        if digest in digests:
            raise StorageUploadError('One of these certificates is already included.')
        digests.add(digest)
        validated.append((file, size, digest))
    category = 'group-tests' if isinstance(target, GroupTest) else 'public-results'
    keys = []
    try:
        for file, _, _ in validated:
            keys.append(upload_result_image(file, category))
        if legacy_primary:
            add_attachment(target, target.results_image_key, 'Original certificate', None)
        return [add_attachment(target, key, file.filename, uploader, size=size, digest=digest)
                for key, (file, size, digest) in zip(keys, validated)]
    except (SQLAlchemyError, StorageConfigurationError, StorageUploadError):
        db.session.rollback()
        discard_failed_uploads(keys)
        raise


def remove_attachment(attachment):
    target = attachment.target
    attachment.removed_at = datetime.utcnow()
    queue_file_deletions([attachment.storage_key])
    if target.results_image_key == attachment.storage_key:
        remaining = active_attachments(target)
        target.results_image_key = remaining[0].storage_key if remaining else None


def remove_primary_attachment(target):
    key = target.results_image_key
    if not key:
        return
    primary = next((item for item in active_attachments(target) if item.storage_key == key), None)
    if primary is None:
        primary = add_attachment(target, key, 'Original certificate', None)
        db.session.flush()
    remove_attachment(primary)


def queue_target_file_deletions(target):
    keys = {item.storage_key for item in target.result_attachments if item.purged_at is None}
    if target.results_image_key:
        keys.add(target.results_image_key)
    queue_file_deletions(keys)


def queue_file_deletions(keys):
    for key in keys:
        if not ResultFileDeletion.query.filter_by(storage_key=key).first():
            db.session.add(ResultFileDeletion(storage_key=key))


def discard_failed_uploads(keys):
    failed = [key for key in keys if not storage_key_in_use(key) and not delete_result_image(key)]
    if failed:
        queue_file_deletions(failed)
        db.session.commit()


def storage_key_in_use(key):
    return db.session.scalar(db.select(_storage_key_in_use(key)))


def _storage_key_in_use(key):
    active = aliased(ResultAttachment)
    return db.or_(
        db.exists().where(active.storage_key == key, active.removed_at.is_(None)),
        db.exists().where(GroupTest.results_image_key == key),
        db.exists().where(PublicResult.results_image_key == key),
        db.exists().where(ResultAnalysisRun.source_kind == 'upload', ResultAnalysisRun.source_reference == key,
                          ResultAnalysisRun.status.in_(('queued', 'analyzing'))),
    )


def purge_removed_attachments():
    pending = ResultFileDeletion.query.filter(
        ~_storage_key_in_use(ResultFileDeletion.storage_key),
    ).order_by(
        ResultFileDeletion.attempted_at.isnot(None), ResultFileDeletion.attempted_at, ResultFileDeletion.id,
    ).limit(50).all()
    processed = set()
    for deletion in pending:
        key = deletion.storage_key
        if key in processed or storage_key_in_use(key):
            continue
        processed.add(key)
        deletion.attempted_at = datetime.utcnow()
        if delete_result_image(key):
            ResultAttachment.query.filter(
                ResultAttachment.storage_key == key, ResultAttachment.removed_at.isnot(None),
                ResultAttachment.purged_at.is_(None),
            ).update({'purged_at': deletion.attempted_at})
            db.session.delete(deletion)
    db.session.commit()
