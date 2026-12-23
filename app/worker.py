"""Entrypoint and lifecycle for the tenant's background services."""

import signal
import time
from threading import Event, Thread, current_thread, main_thread

from sqlalchemy import text
from sqlalchemy.exc import SQLAlchemyError

from . import db
from .saas import (
    instance_status_payload, managed_mode_enabled, report_instance_event, subscription_access_allowed,
    subscription_is_readonly,
)
from .version import APP_VERSION
from .worker_health import WorkerHealth


def _tick(app, name, job, stopped, interval, *, repeat=True, health=None, enabled=None):
    failures = 0
    while not stopped.is_set():
        try:
            with app.app_context():
                ran = enabled is None or enabled()
                if not ran:
                    if health:
                        health.observe(name, 'disabled')
                    worked = False
                else:
                    if health:
                        health.observe(name, 'working')
                    worked = job()
        except Exception as exc:
            failures += 1
            if health:
                health.observe(name, 'retrying')
            app.logger.error('Worker service failed: service=%s type=%s retry_in=%ss',
                             name, type(exc).__name__, min(60, 2 ** min(failures, 6)))
            stopped.wait(min(60, 2 ** min(failures, 6)))
        else:
            if health and ran:
                health.observe(name, 'idle')
            failures = 0
            if not repeat:
                return
            if not worked:
                stopped.wait(interval)


def _analysis_tick():
    from .result_analysis.jobs import process_next_run

    return bool(subscription_access_allowed('result_analysis') and process_next_run())


def _storage_tick():
    from .abuse_protection import purge_expired_grants
    from .rate_limit_storage import purge_expired_rate_limits
    from .result_attachments import purge_removed_attachments

    if subscription_access_allowed() and not subscription_is_readonly():
        purge_removed_attachments()
        purge_expired_grants()
        purge_expired_rate_limits()
    return False


def _discord_service(app, stopped, health):
    from .discord_bot import run_gateway

    _tick(app, 'discord', lambda: run_gateway(app, stopped), stopped, 30, health=health,
          enabled=lambda: subscription_access_allowed('discord_bot'))


def _status_tick():
    pool = db.engine.pool
    with db.engine.connect() as connection:
        connection.execute(text('SELECT 1'))
    if not managed_mode_enabled():
        return False
    result = report_instance_event('status', instance_status_payload(
        component='worker', ready=True,
        pool_checked_out=pool.checkedout() if hasattr(pool, 'checkedout') else 0,
        pool_capacity=pool.size() if callable(getattr(pool, 'size', None)) else 0,
    ))
    if result is False:
        raise RuntimeError('Worker startup status was not accepted')
    return False


def _publish_health(app, health, stopped):
    _tick(app, 'worker-health', health.publish, stopped, 15)
    with app.app_context():
        try:
            health.publish(stopping=True)
        except SQLAlchemyError as exc:
            db.session.rollback()
            app.logger.warning('Worker shutdown health could not be recorded: type=%s', type(exc).__name__)


def run_worker(app, *, once=False, poll_seconds=5):
    from .telegram_worker import poll_callbacks, poll_deliveries, poll_inbox, poll_interactions, poll_responses, run_queue

    polls = (poll_inbox, poll_responses, poll_deliveries, poll_interactions)
    if once:
        for poll in polls:
            with app.app_context():
                poll(maintenance=True)
        for tick in (_storage_tick, _analysis_tick, _status_tick):
            with app.app_context():
                tick()
        return

    stopped = Event()
    health = WorkerHealth()
    threads = []
    def launch(name, target, args, **kwargs):
        thread = Thread(name=name, target=target, args=args, kwargs=kwargs, daemon=True)
        thread.start()
        threads.append(thread)

    handlers = {}
    if current_thread() is main_thread():
        for signum in (signal.SIGTERM, signal.SIGINT):
            handlers[signum] = signal.signal(signum, lambda *_: stopped.set())
    try:
        app.logger.info('Worker starting: version=%s', APP_VERSION)
        for poll in (*polls, poll_callbacks):
            for index in range(3 if poll is poll_inbox else 1):
                name = f'{poll.__name__}-{index}'
                launch(name, run_queue, (app, poll, stopped), maintains=index == 0,
                       interval=1 if poll is poll_interactions else 0.25,
                       observe=lambda state, name=name: health.observe(name, state))
        for name, tick, interval, enabled in (
            ('analysis', _analysis_tick, poll_seconds, lambda: subscription_access_allowed('result_analysis')),
            ('certificate-storage', _storage_tick, 30,
             lambda: subscription_access_allowed() and not subscription_is_readonly()),
        ):
            launch(name, _tick, (app, name, tick, stopped, interval), health=health, enabled=enabled)
        launch('worker-health', _publish_health, (app, health, stopped))
        launch('worker-status', _tick, (app, 'worker-status', _status_tick, stopped, 60), repeat=False)
        launch('discord', _discord_service, (app, stopped, health))
        stopped.wait()
    finally:
        app.logger.info('Worker stopping: version=%s', APP_VERSION)
        stopped.set()
        deadline = time.monotonic() + 8
        for thread in threads:
            thread.join(timeout=max(0, deadline - time.monotonic()))
        if unfinished := [thread.name for thread in threads if thread.is_alive()]:
            app.logger.warning('Worker shut down with unfinished services: %s', ', '.join(unfinished))
        for signum, handler in handlers.items():
            signal.signal(signum, handler)
