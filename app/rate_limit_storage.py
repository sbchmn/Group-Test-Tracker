"""Shared fixed-window counters on the application's existing database."""

import hashlib
import time

import sqlalchemy as sa
from flask import current_app
from limits.storage import Storage
from sqlalchemy.dialects import mysql, postgresql, sqlite
from sqlalchemy.exc import SQLAlchemyError

from . import db
from .models import WebRateLimitCounter


_TABLE = WebRateLimitCounter.__table__


def _milliseconds():
    return time.time_ns() // 1_000_000


def _counter_key(key):
    return hashlib.sha256(key.encode()).hexdigest()


class DatabaseRateLimitStorage(Storage):
    STORAGE_SCHEME = ['gtm-db']
    base_exceptions = SQLAlchemyError

    def incr(self, key, expiry, amount=1):
        key = _counter_key(key)
        now = _milliseconds()
        data = {'key': key, 'hits': amount, 'expires_at': now + expiry * 1000}
        expired = _TABLE.c.expires_at <= now
        hits = sa.case((expired, amount), else_=_TABLE.c.hits + amount)
        expires_at = sa.case((expired, data['expires_at']), else_=_TABLE.c.expires_at)
        with db.engine.begin() as connection:
            dialect = connection.dialect.name
            if dialect == 'mysql':
                # MySQL evaluates assignments left-to-right. Read the old expiry for hits.
                statement = mysql.insert(_TABLE).values(**data).on_duplicate_key_update([
                    ('hits', hits), ('expires_at', expires_at),
                ])
            else:
                insert = postgresql.insert if dialect == 'postgresql' else sqlite.insert
                statement = insert(_TABLE).values(**data).on_conflict_do_update(
                    index_elements=[_TABLE.c.key], set_={'hits': hits, 'expires_at': expires_at},
                )
            connection.execute(statement)
            return connection.scalar(sa.select(_TABLE.c.hits).where(_TABLE.c.key == key))

    def _value(self, key, column, now):
        with db.engine.connect() as connection:
            return connection.scalar(sa.select(column).where(
                _TABLE.c.key == _counter_key(key), _TABLE.c.expires_at > now,
            ))

    def get(self, key):
        return self._value(key, _TABLE.c.hits, _milliseconds()) or 0

    def get_expiry(self, key):
        now = _milliseconds()
        expires_at = self._value(key, _TABLE.c.expires_at, now)
        return (expires_at or now) / 1000

    def check(self):
        try:
            with db.engine.connect() as connection:
                connection.execute(sa.select(_TABLE.c.key).limit(1))
        except SQLAlchemyError:
            return False
        return True

    def reset(self):
        with db.engine.begin() as connection:
            return connection.execute(sa.delete(_TABLE)).rowcount

    def clear(self, key):
        with db.engine.begin() as connection:
            connection.execute(sa.delete(_TABLE).where(_TABLE.c.key == _counter_key(key)))


def purge_expired_rate_limits():
    if current_app.config['RATELIMIT_STORAGE_URI'] != 'gtm-db://':
        return
    now = _milliseconds()
    with db.engine.begin() as connection:
        keys = connection.scalars(sa.select(_TABLE.c.key).where(
            _TABLE.c.expires_at <= now,
        ).order_by(_TABLE.c.expires_at).limit(5000)).all()
        if keys:
            connection.execute(sa.delete(_TABLE).where(_TABLE.c.key.in_(keys), _TABLE.c.expires_at <= now))
