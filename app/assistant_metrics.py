"""Shared daily counters. Store neither user identifiers nor conversation content."""

from datetime import datetime, timedelta

from flask import current_app
from sqlalchemy.dialects import mysql, postgresql, sqlite
from sqlalchemy.exc import SQLAlchemyError

from . import db
from .models import AssistantDailyUsage

COST_SCALE = 100_000_000


def record(stats, channel):
    table = AssistantDailyUsage.__table__
    counts = dict(
        turns=1, lookups=int(stats['lookup']), misses=int(stats['miss']),
        clarifications=int(stats['clarification']), fallbacks=int(bool(stats['fallbacks'])),
        ms=stats['ms'], priced=int(stats['usd'] is not None),
        cost_units=round((stats['usd'] or 0) * COST_SCALE),
    )
    values = dict(day=datetime.utcnow().date(), channel=channel, **counts)
    increments = {name: table.c[name] + value for name, value in counts.items()}
    dialect = db.engine.dialect.name
    if dialect in ('mysql', 'mariadb'):
        statement = mysql.insert(table).values(values).on_duplicate_key_update(**increments)
    else:
        driver = postgresql if dialect == 'postgresql' else sqlite
        statement = driver.insert(table).values(values).on_conflict_do_update(
            index_elements=[table.c.day, table.c.channel], set_=increments,
        )
    try:
        # Accounting failures must not roll back the response or its quota reservation.
        with db.engine.begin() as connection:
            connection.execute(statement)
    except SQLAlchemyError:
        current_app.logger.warning('Unable to update daily assistant usage.')


def daily():
    since = datetime.utcnow().date() - timedelta(days=29)
    return AssistantDailyUsage.query.filter(AssistantDailyUsage.day >= since).order_by(
        AssistantDailyUsage.day.desc(), AssistantDailyUsage.channel,
    ).all()
