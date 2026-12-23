import secrets
from datetime import datetime, timedelta

from sqlalchemy import or_

from .. import db
from ..saas import subscription_access_allowed
from ..models import PublicResult, ResultAnalysisRun, ResultAttachment
from .providers import build_provider
from .providers.base import ProviderError
from .diagnostics import append_provider_diagnostic, log_ai_failure
from .service import persist_extraction
from .settings import ProviderConfigurationError, get_analysis_settings, provider_config
from .sources import SourceError, acquire_run_source
from .types import AnalysisContext


def claim_next_run():
    if not subscription_access_allowed('result_analysis'):
        return None
    now = datetime.utcnow()
    candidate = ResultAnalysisRun.query.filter(
        or_(
            (ResultAnalysisRun.status == 'queued') & or_(ResultAnalysisRun.next_attempt_at.is_(None), ResultAnalysisRun.next_attempt_at <= now),
            (ResultAnalysisRun.status == 'analyzing') & (ResultAnalysisRun.lease_expires_at < now),
        )
    ).order_by(ResultAnalysisRun.queued_at, ResultAnalysisRun.id).first()
    if not candidate:
        # End the read transaction so the next poll receives a fresh snapshot.
        # This is required for databases such as MySQL that default to
        # REPEATABLE READ isolation.
        db.session.rollback()
        return None
    token = secrets.token_hex(24)
    settings = get_analysis_settings()
    updated = ResultAnalysisRun.query.filter(
        ResultAnalysisRun.id == candidate.id,
        or_(
            (ResultAnalysisRun.status == 'queued') & or_(ResultAnalysisRun.next_attempt_at.is_(None), ResultAnalysisRun.next_attempt_at <= now),
            (ResultAnalysisRun.status == 'analyzing') & (ResultAnalysisRun.lease_expires_at < now),
        ),
    ).update({
        ResultAnalysisRun.status: 'analyzing',
        ResultAnalysisRun.lease_token: token,
        ResultAnalysisRun.lease_expires_at: now + timedelta(seconds=settings['lease_seconds']),
        ResultAnalysisRun.started_at: now,
        ResultAnalysisRun.attempt_count: ResultAnalysisRun.attempt_count + 1,
    }, synchronize_session=False)
    db.session.commit()
    if not updated:
        return None
    return ResultAnalysisRun.query.filter_by(id=candidate.id, lease_token=token).first()


def _target_context(run):
    target = run.target
    names = tuple(item.get('name', '') for item in (getattr(target, 'lab_test_details', None) or []))
    return AnalysisContext(
        title=target.title,
        compound=getattr(target, 'compound', None),
        existing_test_names=names,
    )


def _set_telegram_submission_status(run, status):
    # Match the review flow's lock order by locking the result before flushing the run.
    with db.session.no_autoflush:
        result = run.public_result
        if result is None or result.submission_platform != 'telegram':
            return False
        result = db.session.get(PublicResult, result.id, with_for_update=True, populate_existing=True)
    if result is None or result.publication_status not in {'queued', 'needs_review', 'failed'}:
        return False
    result.publication_status = status
    return True


def _fail_run(run, code, message, exc, transient=False):
    if _discarded_draft_source(run):
        _skip_removed_source(run)
        return
    run.error_code = str(code or 'analysis_failed')[:60]
    run.error_message = str(message or 'Analysis failed.')[:500]
    run.lease_token = None
    run.lease_expires_at = None
    if transient and run.attempt_count < run.max_attempts:
        run.status = 'queued'
        run.next_attempt_at = datetime.utcnow() + timedelta(seconds=min(300, 15 * (2 ** max(0, run.attempt_count - 1))))
    else:
        run.status = 'failed'
        run.completed_at = datetime.utcnow()
        _set_telegram_submission_status(run, 'failed')
    log_ai_failure(
        'report_source' if isinstance(exc, SourceError) else 'report_analysis',
        run.provider, exc, reason=code, run_id=run.id, attempt=run.attempt_count,
        outcome='retry_scheduled' if run.status == 'queued' else 'failed',
    )
    db.session.commit()


def _refresh_draft(run):
    if run.public_result and run.public_result.submission_platform == PublicResult.TELEGRAM_DRAFT:
        try:
            from ..telegram_coa_editor import refresh_for_analysis

            refresh_for_analysis(run)
        except Exception as exc:
            db.session.rollback()
            log_ai_failure('telegram_draft_refresh', run.provider, exc, reason='delivery_error', run_id=run.id)


def _discarded_draft_source(run):
    if (run.attachment_id is None or not run.public_result
            or run.public_result.submission_platform != PublicResult.TELEGRAM_DRAFT):
        return False
    attachment = db.session.get(ResultAttachment, run.attachment_id, with_for_update=True, populate_existing=True)
    return attachment is None or attachment.removed_at is not None


def _skip_removed_source(run):
    run.status = 'superseded'
    run.completed_at = datetime.utcnow()
    run.lease_token = None
    run.lease_expires_at = None
    db.session.commit()


def process_run(run):
    if not subscription_access_allowed('result_analysis'):
        return None
    try:
        config = provider_config(run.provider)
        if config['model'] != run.provider_model:
            config['model'] = run.provider_model
        provider = build_provider(config)
        settings = get_analysis_settings()
        document = acquire_run_source(run, provider.capabilities, settings)
        run.source_sha256 = document.sha256
        run.source_content_type = document.content_type
        run.source_size_bytes = len(document.raw_bytes)
        if not run.bypass_duplicate_check:
            duplicate_query = ResultAnalysisRun.query.filter(
                ResultAnalysisRun.id != run.id,
                ResultAnalysisRun.source_sha256 == document.sha256,
                ResultAnalysisRun.provider == run.provider,
                ResultAnalysisRun.schema_version == run.schema_version,
                ResultAnalysisRun.status.in_(('needs_review', 'applied')),
            )
            if run.group_test_id is not None:
                duplicate_query = duplicate_query.filter(ResultAnalysisRun.group_test_id == run.group_test_id)
            else:
                duplicate_query = duplicate_query.filter(ResultAnalysisRun.public_result_id == run.public_result_id)
            duplicate = duplicate_query.first()
            if duplicate:
                run.status = 'superseded'
                run.completed_at = datetime.utcnow()
                run.error_code = 'duplicate_source'
                run.error_message = f'An equivalent analysis already exists as run {duplicate.id}.'
                run.lease_token = None
                run.lease_expires_at = None
                db.session.commit()
                _refresh_draft(run)
                return run
        extraction = provider.analyze(document, _target_context(run))
        if _discarded_draft_source(run):
            _skip_removed_source(run)
            return run
        persist_extraction(run, extraction)
        notify_telegram = _set_telegram_submission_status(run, 'needs_review')
        run.lease_token = None
        run.lease_expires_at = None
        db.session.commit()
        if notify_telegram:
            try:
                from ..telegram_result_review import notify_review_ready
                notify_review_ready(run)
            except Exception as exc:
                db.session.rollback()
                log_ai_failure('telegram_review_notice', run.provider, exc, reason='delivery_error', run_id=run.id)
    except SourceError as exc:
        _fail_run(run, exc.code, exc.safe_message, exc, transient=exc.transient)
    except ProviderError as exc:
        append_provider_diagnostic(
            run.provider, 'report_analysis', run.provider_model, 'failed', exception=exc, run_id=run.id,
        )
        _fail_run(run, exc.code, exc.safe_message, exc, transient=exc.transient)
    except ValueError as exc:
        append_provider_diagnostic(
            run.provider, 'report_analysis', run.provider_model, 'failed', exception=exc, run_id=run.id,
        )
        if isinstance(exc, ProviderConfigurationError):
            _fail_run(run, exc.reason, 'Check the result analysis provider configuration.', exc)
        else:
            _fail_run(run, 'invalid_provider_response', 'The provider returned an invalid structured response.', exc)
    except Exception as exc:
        append_provider_diagnostic(
            run.provider, 'report_analysis', run.provider_model, 'failed', exception=exc, run_id=run.id,
            include_detail=False,
        )
        _fail_run(run, 'analysis_internal_error', 'The analysis worker encountered an internal error.', exc)
    if run.status in {'needs_review', 'failed'}:
        _refresh_draft(run)
    return run


def process_next_run():
    run = claim_next_run()
    return process_run(run) if run else None
