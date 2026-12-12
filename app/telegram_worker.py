"""Poll each Telegram queue independently of lab analysis and the other queue."""

import time
from datetime import datetime

from . import db
from .models import TelegramDelivery, TelegramInbox
from .saas import subscription_access_allowed, subscription_is_readonly
from .telegram_delivery import plan_next_digest, process_next_delivery, reconcile_digests
from .telegram_queue import process_next_update, reap
from .telegram_responses import process_next_response


def poll_inbox(maintenance=False):
    if maintenance:
        reap(TelegramInbox, datetime.utcnow())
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
    from .telegram_interactions import cleanup_due_interactions

    if subscription_is_readonly() or not subscription_access_allowed():
        return False
    for label, operation in (
        ('interaction_cleanup', cleanup_due_interactions), ('moderation', maintain_messages), ('notices', deliver_notices),
    ):
        try:
            operation()
        except Exception as exc:
            db.session.rollback()
            from flask import current_app
            current_app.logger.error('Telegram workflow maintenance failed: operation=%s type=%s',
                                     label, type(exc).__name__)
    return False


def run_queue(app, poll, stopped, *, maintains=True, interval=0.25):
    next_maintenance = 0
    while not stopped.is_set():
        with app.app_context():
            try:
                maintenance = maintains and time.monotonic() >= next_maintenance
                worked = poll(maintenance=maintenance)
                if maintenance:
                    from .notifications import _get_config
                    from .telegram_health import heartbeat
                    heartbeat(_get_config('telegram_bot_token'), poll.__name__)
                    next_maintenance = time.monotonic() + 60
            except Exception as exc:
                db.session.rollback()
                app.logger.error('Telegram queue poll failed: queue=%s type=%s', poll.__name__, type(exc).__name__)
                worked = False
        if not worked:
            stopped.wait(interval)
