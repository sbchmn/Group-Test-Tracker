"""Opt-in migration checks for an empty, disposable MySQL or PostgreSQL database."""

from concurrent.futures import ThreadPoolExecutor
from datetime import datetime
import os
from pathlib import Path
from threading import Barrier
from types import SimpleNamespace

from flask_migrate import downgrade, upgrade
import pytest
from sqlalchemy import MetaData, Table, inspect, select
from sqlalchemy.engine import make_url

from app import create_app, db
from app import bst_cooldowns as cooldowns
from app.models import BSTEvent, BSTGroup, BSTGroupDelegate, BSTNotice, BSTSuspension, BSTTopic, BSTVendor


@pytest.mark.skipif(not os.environ.get('GTM_BST_TEST_DATABASE'), reason='requires an empty disposable test database')
def test_real_database_bst_upgrade_and_rollback():
    uri = os.environ['GTM_BST_TEST_DATABASE']
    target = make_url(uri)
    assert target.get_backend_name() in {'mysql', 'postgresql'}
    assert target.host in {'127.0.0.1', 'localhost'} and target.database == 'bst_test'
    app = create_app({'TESTING': True, 'SQLALCHEMY_DATABASE_URI': uri})
    migrations = str(Path(__file__).resolve().parents[1] / 'migrations')
    now = datetime(2026, 1, 1, 12)

    with app.app_context():
        assert not inspect(db.engine).get_table_names(), 'Use an empty disposable database.'
        upgrade(directory=migrations, revision='2b7c8de42f19')
        with db.engine.begin() as connection:
            meta = MetaData()
            topics = Table('bst_topics', meta, autoload_with=connection)
            sellers = Table('bst_vendors', meta, autoload_with=connection)
            events = Table('bst_events', meta, autoload_with=connection)
            notices = Table('bst_notices', meta, autoload_with=connection)
            for thread in (7, 8):
                topic_id = connection.execute(topics.insert().values(
                    chat_id='-10042', thread_id=thread, name=f'Fixture {thread}', code=f'fixture{thread}',
                    enabled=True, options={}, version=1,
                )).inserted_primary_key[0]
                for uid, status in [('1', 'approved'), ('2', 'approved' if thread == 7 else 'revoked'), ('3', 'pending')]:
                    profile = {'vendor_name': f'Seller {uid}'}
                    seller_id = connection.execute(sellers.insert().values(
                        topic_id=topic_id, telegram_user_id=uid, status=status, is_approved=status == 'approved',
                        draft=profile, approved=profile if status != 'pending' else {}, verification={},
                        version=1, created_at=now, submitted_at=now if status == 'pending' else None,
                    )).inserted_primary_key[0]
                    event_id = connection.execute(events.insert().values(
                        topic_id=topic_id, vendor_id=seller_id, action='submit' if status == 'pending' else 'approve',
                        details={}, created_at=now,
                    )).inserted_primary_key[0]
                    connection.execute(notices.insert().values(
                        event_id=event_id, recipient=f'tg:{uid}', subject='Fixture', body='Legacy notice',
                        attempts=0, next_attempt_at=now, complete=False,
                    ))
        upgrade(directory=migrations)
        assert BSTVendor.query.count() == 3
        assert BSTVendor.query.filter_by(telegram_user_id='1').one().is_approved
        assert BSTVendor.query.filter_by(telegram_user_id='2').one().status == 'pending'
        assert BSTVendor.query.filter_by(telegram_user_id='3').one().submitted_at == now
        assert BSTEvent.query.filter_by(action='migration_snapshot').count() == 6
        assert BSTNotice.query.count() == 6
        assert {'bst_suspensions', 'bst_cooldown_departures'} <= set(inspect(db.engine).get_table_names())
        db.session.remove()

        downgrade(directory=migrations, revision='8bc2d49e1f30')
        assert not {'bst_suspensions', 'bst_cooldown_departures'} & set(inspect(db.engine).get_table_names())
        with db.engine.begin() as connection:
            group_id = connection.execute(select(BSTGroup.id)).scalar_one()
            connection.execute(BSTGroupDelegate.__table__.insert().values(
                group_id=group_id, telegram_user_id='41', permissions=['sellers']))
            seller_id = connection.execute(select(BSTVendor.id).where(BSTVendor.telegram_user_id == '1')).scalar_one()
            connection.execute(BSTVendor.__table__.update().where(BSTVendor.id == seller_id).values(
                suspended=True, suspended_until=None, tag_applied='Suspended'))
        upgrade(directory=migrations)
        assert BSTSuspension.query.filter_by(vendor_id=seller_id).one().ends_at is None
        assert db.session.get(BSTVendor, seller_id).tag_confirmed == 'Suspended'
        assert db.session.get(BSTGroupDelegate, (group_id, '41')).permissions == ['sellers']
        assert BSTNotice.query.count() == 6

        actor = SimpleNamespace(id=1, is_authenticated=True, is_active=True, is_admin=True)
        seller = BSTVendor.query.filter_by(telegram_user_id='3').one()
        seller.status, seller.is_approved = 'approved', True
        moving, staying = BSTTopic.query.order_by(BSTTopic.id).all()
        cooldowns.configure(moving, None, 'Shared', 60, 2, web_user=actor)
        cooldowns.configure(staying, moving.cooldown_pool_id, '', None, None, web_user=actor)
        assert cooldowns.reserve(moving, seller, 'message:10') is None
        db.session.commit()
        cooldowns.configure(moving, None, 'New', 60, 1, web_user=actor)
        assert cooldowns.posting_eligibility(staying, seller).remaining == 1
        assert cooldowns.posting_eligibility(moving, seller).remaining == 0
        topic_id, seller_id = staying.id, seller.id

    start = Barrier(4, timeout=30)

    def attempt(number):
        with app.app_context():
            topic = db.session.get(BSTTopic, topic_id)
            seller = db.session.get(BSTVendor, seller_id)
            start.wait()
            rejection = cooldowns.reserve(topic, seller, f'message:{number}')
            db.session.commit()
            return rejection

    with ThreadPoolExecutor(max_workers=4) as threads:
        results = list(threads.map(attempt, range(11, 15)))
    assert results.count(None) == 1
    assert all(cooldowns.COOLDOWN_REASON in rejection for rejection in results if rejection is not None)
    with app.app_context():
        with pytest.raises(SystemExit) as failure:
            downgrade(directory=migrations, revision='a70dc6f826e2')
        assert failure.value.code == 1
        assert 'bst_cooldown_departures' in inspect(db.engine).get_table_names()
