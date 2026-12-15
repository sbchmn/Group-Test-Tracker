"""Persist one bounded, credential-free worker snapshot for the web component."""

import json
from datetime import datetime
from threading import Lock
from time import time

from flask import current_app
from sqlalchemy import func, select
from sqlalchemy.exc import SQLAlchemyError

from . import db
from .models import NotificationConfig, ResultAnalysisRun
from .saas import subscription_access_allowed
from .telegram_queue import queue_guard
from .version import APP_VERSION


_KEY = 'internal_worker_health'
_STALE_SECONDS = 120


class WorkerHealth:
    def __init__(self):
        self.started = time()
        self.services = {}
        self.lock = Lock()

    def observe(self, name, state):
        with self.lock:
            service = self.services.setdefault(name, {'failures': 0, 'recoveries': 0})
            if state == 'retrying':
                service['failures'] += 1
            elif state == 'idle' and service.get('state') == 'recovering':
                service['recoveries'] += 1
            elif state == 'working' and service.get('state') in {'retrying', 'recovering'}:
                state = 'recovering'
            service.update(state=state, observed_at=time())

    def publish(self, *, stopping=False):
        with self.lock:
            services = {name: dict(service) for name, service in self.services.items()}
        pool = db.engine.pool
        snapshot = {
            'started': self.started, 'heartbeat': time(), 'version': APP_VERSION,
            'stopping': stopping, 'services': services,
            'connections': pool.checkedout() if callable(getattr(pool, 'checkedout', None)) else None,
            'pool_size': pool.size() if callable(getattr(pool, 'size', None)) else None,
        }
        queue_guard('worker-health')
        row = NotificationConfig.query.filter_by(key=_KEY).first()
        if row:
            previous = _read(row)
            if previous.get('started', 0) > self.started and (
                stopping or snapshot['heartbeat'] - previous['heartbeat'] <= _STALE_SECONDS
            ):
                db.session.rollback()
                return
        if row is None:
            row = NotificationConfig(key=_KEY)
            db.session.add(row)
        row.value = json.dumps(snapshot, separators=(',', ':'))
        db.session.commit()


def _read(row):
    try:
        snapshot = json.loads(row.value)
    except (TypeError, ValueError):
        snapshot = None
    if isinstance(snapshot, dict) and {'started', 'heartbeat', 'services', 'stopping'} <= snapshot.keys():
        return snapshot
    current_app.logger.error('Stored worker health snapshot is unreadable')
    return {}


def worker_dashboard():
    try:
        row = NotificationConfig.query.filter_by(key=_KEY).first()
    except SQLAlchemyError as exc:
        db.session.rollback()
        current_app.logger.warning('Worker health storage unavailable: type=%s', type(exc).__name__)
        return {'state': 'Unavailable'}
    if row is None or not (snapshot := _read(row)):
        return {'state': 'Unknown - no heartbeat recorded'}
    now = time()
    snapshot['age'] = max(0, int(now - snapshot['heartbeat']))
    snapshot['uptime'] = max(0, int(snapshot['heartbeat'] - snapshot['started']))
    snapshot['state'] = ('Stale' if snapshot['age'] > _STALE_SECONDS else
                         'Stopping' if snapshot['stopping'] else 'Running')
    for service in snapshot['services'].values():
        service['age'] = max(0, int(now - service['observed_at']))
    return snapshot


def analysis_dashboard():
    if not subscription_access_allowed('result_analysis'):
        return {'state': 'Not entitled or subscription unavailable'}
    from .result_analysis.settings import get_analysis_settings

    try:
        settings = get_analysis_settings()
        provider = settings['providers'][settings['provider']]
        state = ('Disabled' if not settings['enabled'] else 'Not configured' if not (
            provider['enabled'] and provider['api_key']
        ) else 'Configured - provider availability not verified')
        run = ResultAnalysisRun
        rows = db.session.execute(select(run.status, func.count(), func.min(run.queued_at)).where(
            run.status.in_(('queued', 'analyzing', 'failed', 'needs_review', 'applied')),
        ).group_by(run.status))
        stats = {status: (count, oldest) for status, count, oldest in rows}
    except SQLAlchemyError as exc:
        db.session.rollback()
        current_app.logger.warning('Analysis health storage unavailable: type=%s', type(exc).__name__)
        return {'state': 'Unavailable'}
    queued, oldest = stats.get('queued', (0, None))
    return {'state': state, 'queued': queued, 'active': stats.get('analyzing', (0, None))[0],
            'oldest_seconds': max(0, int((datetime.utcnow() - oldest).total_seconds())) if oldest else None,
            'failed': stats.get('failed', (0, None))[0],
            'completed': sum(stats.get(status, (0, None))[0] for status in ('needs_review', 'applied'))}
