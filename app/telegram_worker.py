"""Poll each Telegram queue independently of lab analysis and the other queue."""

import time
from datetime import datetime

from . import db
from .models import TelegramDelivery, TelegramInbox
from .saas import subscription_access_allowed, subscription_is_readonly
from .telegram_delivery import plan_next_digest, process_next_delivery, reconcile_digests
from .telegram_queue import process_next_update, reap


def poll_inbox(maintenance=False):
    if maintenance:
        reap(TelegramInbox, datetime.utcnow())
    if subscription_is_readonly() or not subscription_access_allowed():
        return False
    return process_next_update()


def poll_deliveries(maintenance=False):
    if maintenance:
        now = datetime.utcnow()
        reconcile_digests(now)
        reap(TelegramDelivery, now)
    if subscription_is_readonly() or not subscription_access_allowed():
        return False
    planned = plan_next_digest()
    return process_next_delivery() or planned


def run_queue(app, poll, stopped):
    next_maintenance = 0
    while not stopped.is_set():
        with app.app_context():
            try:
                maintenance = time.monotonic() >= next_maintenance
                worked = poll(maintenance=maintenance)
                if maintenance:
                    next_maintenance = time.monotonic() + 60
            except Exception as exc:
                db.session.rollback()
                app.logger.error('Telegram queue poll failed: queue=%s type=%s', poll.__name__, type(exc).__name__)
                worked = False
        if not worked:
            stopped.wait(1)
