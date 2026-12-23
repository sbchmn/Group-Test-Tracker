"""Poll each Telegram queue independently of lab analysis and the other queue."""

import time
from datetime import datetime

from flask import current_app
from sqlalchemy import inspect
from sqlalchemy.exc import DBAPIError, SQLAlchemyError

from . import db
from .models import ResultChatState, TelegramDelivery, TelegramInbox
from .saas import subscription_access_allowed, subscription_is_readonly
from .telegram_delivery import plan_next_digest, process_next_delivery, reconcile_digests
from .telegram_queue import process_next_update, reap
from .telegram_responses import process_next_response


def poll_inbox(maintenance=False):
    if maintenance:
        now = datetime.utcnow()
        # The shared worker runs this every minute even without incoming questions.
        # Reuse the inbox maintenance commit for both bots' expired state.
        db.session.execute(db.delete(ResultChatState).where(ResultChatState.expires_at <= now))
        reap(TelegramInbox, now)
    if subscription_is_readonly() or not subscription_access_allowed():
        return False
    return process_next_update()


def poll_callbacks(maintenance=False):
    if subscription_is_readonly() or not subscription_access_allowed():
        return False
    return process_next_update(callbacks_only=True)


def poll_deliveries(maintenance=False):
    if maintenance:
        now = datetime.utcnow()
        reconcile_digests(now)
        reap(TelegramDelivery, now)
    if subscription_is_readonly() or not subscription_access_allowed():
        return False
    if maintenance:
        from .notifications import _get_config
        from .telegram_client import TelegramFailure
        from .telegram_migration import reconcile_configured_chats

        token = _get_config('telegram_bot_token')
        if token:
            try:
                reconcile_configured_chats(token)
            except TelegramFailure as exc:
                from flask import current_app
                current_app.logger.warning('Telegram chat migration reconciliation failed: %s', exc.code)
    planned = plan_next_digest()
    return process_next_delivery() or planned


def poll_responses(maintenance=False):
    if subscription_is_readonly() or not subscription_access_allowed():
        return False
    return process_next_response()


def poll_interactions(maintenance=False):
    from .bst_moderation import maintain_messages
    from .bst_service import deliver_notices
    from .bst_tags import maintain_tags
    from .telegram_interactions import cleanup_due_interactions

    if subscription_is_readonly() or not subscription_access_allowed():
        return False
    retry = current_app.extensions.setdefault('telegram_maintenance_retry', {})
    for label, operation in (
        ('interaction_cleanup', cleanup_due_interactions), ('moderation', maintain_messages), ('notices', deliver_notices),
        ('member_tags', maintain_tags),
    ):
        if time.monotonic() < retry.get(label, (0, 0))[1]:
            continue
        try:
            operation()
        except Exception as exc:
            db.session.rollback()
            failures = retry.get(label, (0, 0))[0] + 1
            hint = _maintenance_failure_hint(label, exc)
            delay = 60 if hint == 'migration_required' else min(60, 2 ** min(failures, 6))
            retry[label] = (failures, time.monotonic() + delay)
            current_app.logger.error('Telegram workflow maintenance failed: operation=%s type=%s category=%s retry_in=%ss',
                                     label, type(exc).__name__, hint, delay)
            if hint == 'migration_required':
                current_app.logger.error(
                    'B/S/T notices require bst_notices.started_at and bst_notices.delivery_error '
                    '(migration 2b7c8de42f19). Check db current against the worker database before applying migrations.'
                )
        else:
            retry.pop(label, None)
    return False


def _maintenance_failure_hint(label, exc):
    if not isinstance(exc, DBAPIError):
        return 'internal_error'
    if exc.connection_invalidated:
        return 'database_connection_lost'
    original = exc.orig
    if label == 'notices':
        state = getattr(original, 'sqlstate', None) or getattr(original, 'pgcode', None)
        if state in {'42P01', '42703'} or (
            db.engine.dialect.name in {'mysql', 'mariadb'} and original.args[:1] in {(1054,), (1146,)}
        ):
            return 'migration_required'
        if getattr(original, 'sqlite_errorname', None) == 'SQLITE_ERROR':
            try:
                inspector = inspect(db.engine)
                if not inspector.has_table('bst_notices') or not {'started_at', 'delivery_error'} <= {
                    column['name'] for column in inspector.get_columns('bst_notices')
                }:
                    return 'migration_required'
            except SQLAlchemyError:
                return 'database_schema_check_failed'
    return 'database_operation_failed'


def run_queue(app, poll, stopped, *, maintains=True, interval=0.25, observe=None):
    next_maintenance = 0
    failures = 0
    while not stopped.is_set():
        with app.app_context():
            try:
                if observe:
                    observe('working')
                maintenance = maintains and time.monotonic() >= next_maintenance
                worked = poll(maintenance=maintenance)
                if maintenance:
                    from .notifications import _get_config
                    from .telegram_health import heartbeat
                    heartbeat(_get_config('telegram_bot_token'), poll.__name__)
                    next_maintenance = time.monotonic() + 60
            except Exception as exc:
                db.session.rollback()
                failures += 1
                delay = min(60, 2 ** min(failures, 6))
                if observe:
                    observe('retrying')
                app.logger.error('Telegram queue poll failed: queue=%s type=%s retry_in=%ss',
                                 poll.__name__, type(exc).__name__, delay)
            else:
                failures = 0
                if observe:
                    degraded = poll is poll_interactions and app.extensions.get('telegram_maintenance_retry')
                    observe('degraded' if degraded else 'idle')
        if failures:
            stopped.wait(delay)
            continue
        if not worked:
            stopped.wait(interval)
