import os
from concurrent.futures import ThreadPoolExecutor

import pytest

from app import create_app, db
from app.models import WebRateLimitCounter
from app.rate_limit_storage import DatabaseRateLimitStorage, purge_expired_rate_limits


@pytest.mark.parametrize('backend', ['sqlite', 'postgresql'])
def test_database_rate_limit_updates_are_atomic_and_expire(tmp_path, monkeypatch, backend):
    if backend == 'postgresql':
        uri = os.environ.get('TEST_RATE_LIMIT_POSTGRES_URI')
        if not uri:
            pytest.skip('Set TEST_RATE_LIMIT_POSTGRES_URI to a disposable PostgreSQL database.')
    else:
        uri = f'sqlite:///{tmp_path / "limits.db"}'
    monkeypatch.delenv('RATELIMIT_STORAGE_URI', raising=False)
    config = {'TESTING': True, 'SQLALCHEMY_DATABASE_URI': uri}
    if backend == 'sqlite':
        config['RATELIMIT_STORAGE_URI'] = 'gtm-db://'
    apps = [create_app(config) for _ in range(2)]
    assert all(app.config['RATELIMIT_STORAGE_URI'] == 'gtm-db://' for app in apps)
    store = DatabaseRateLimitStorage()
    now = 120_000
    monkeypatch.setattr('app.rate_limit_storage._milliseconds', lambda: now)

    with apps[0].app_context():
        WebRateLimitCounter.__table__.create(db.engine)
    try:
        def hit(i):
            with apps[i % 2].app_context():
                return store.incr('same-window', expiry=60)

        with ThreadPoolExecutor(max_workers=6) as pool:
            assert sorted(pool.map(hit, range(30))) == list(range(1, 31))
        with apps[1].app_context():
            assert store.get('same-window') == 30
            assert store.get_expiry('same-window') == 180
            now = 180_000
            assert store.get('same-window') == 0
            assert store.incr('same-window', expiry=60, amount=3) == 3
            assert store.get_expiry('same-window') == 240
            now = 241_000
            purge_expired_rate_limits()
            assert WebRateLimitCounter.query.count() == 0
    finally:
        with apps[0].app_context():
            WebRateLimitCounter.__table__.drop(db.engine)
