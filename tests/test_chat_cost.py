"""Repeatable SQLite statement counts for the public conversation path."""

from collections import Counter
from datetime import datetime, timedelta
from unittest.mock import patch

from sqlalchemy import event, text

from app import db
from app.bot_facts import _candidates, publish
from app.models import PublicBotFact, ResultChatState, User
from app.result_chat import _reserve, remember
from app.telegram_worker import poll_inbox
from tests.test_result_chat import app
from tests.test_peptide_chat import question


def test_four_turn_cost(app):
    statements = []

    def trace(conn, cursor, sql, *args):
        statements.append(sql.split()[0])

    event.listen(db.engine, 'before_cursor_execute', trace)
    counts = []
    try:
        for i, q in enumerate(
            ['any Tirz COAs?', 'just the 30s from Shed GB 3', 'only Endo', 'how did it turn out?']
        ):
            statements.clear()
            answer = question(q)
            remember('s', i + 1, answer)
            counts.append(len(statements))
            print(i, len(statements), Counter(statements))
            assert answer.links
            assert not {'ROLLBACK', 'SAVEPOINT', 'DELETE'} & set(statements)
        assert '0.1 EU/mL' in answer.text and '99.1%' not in answer.text
        assert sum(counts) <= 40
    finally:
        event.remove(db.engine, 'before_cursor_execute', trace)
    sizes = (
        db.session.execute(text("select length(context) from result_chat_state where key like 'reply:%'"))
        .scalars()
        .all()
    )
    print('Context sizes', sizes)
    assert len(sizes) == 4 and max(sizes) < 256


def test_worker_expires_state_without_questions(app):
    admin = User.query.one()
    publish(admin, 'Keep this public note.')
    now = datetime.utcnow()
    for key in ('reply:s:1', 'suggest:old', 'min:old', 'day:old'):
        db.session.add(ResultChatState(key=key, expires_at=now - timedelta(minutes=1)))
    db.session.add(ResultChatState(key='reply:s:2', expires_at=now + timedelta(minutes=1)))
    db.session.commit()
    with patch('app.telegram_worker.process_next_update', return_value=False):
        poll_inbox(maintenance=True)
    db.session.remove()
    assert ResultChatState.query.one().key == 'reply:s:2'
    assert PublicBotFact.query.count() == 1


def test_failed_minute_reservation_does_not_use_daily_budget(app):
    config = {'qa_daily': 2, 'qa_minute': 1}
    assert _reserve('tg:1', config)
    assert not _reserve('tg:1', config)
    assert _reserve('dc:2', config)
    assert not _reserve('tg:3', config)
    assert ResultChatState.query.count() == 3


def test_index_tracks_edits(app):
    admin = User.query.one()
    for index in range(1, 51):
        publish(admin, f'Shed GB#{index} reached MOQ.')
    rows = list(_candidates({'3'}, {'moq'}, set(), [], None))
    assert len(rows) == 1
    row = db.session.get(PublicBotFact, rows[0].id)
    publish(admin, 'Shed GB#51 had M/P/E.', row)
    assert not list(_candidates({'3'}, set(), set(), [], None))
    assert len(list(_candidates(set(), {'coverage'}, set(), [], None))) == 1
