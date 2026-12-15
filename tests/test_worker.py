from concurrent.futures import ThreadPoolExecutor
from pathlib import Path
from tempfile import TemporaryDirectory
from threading import Event
from unittest.mock import patch

import pytest
from sqlalchemy import text

from app import create_app, db
from app.saas import subscription_access_allowed
from app.telegram_worker import poll_interactions


@pytest.fixture
def worker_app():
    with TemporaryDirectory(prefix='gtt-worker-test-') as directory:
        app = create_app({
            'TESTING': True,
            'SECRET_KEY': 'worker-test-only',
            'SQLALCHEMY_DATABASE_URI': f'sqlite:///{Path(directory, "worker.db")}',
        })
        yield app
        with app.app_context():
            db.engine.dispose()


def test_worker_once_keeps_telegram_available_on_core(worker_app, monkeypatch):
    monkeypatch.setenv('GTT_DEPLOYMENT_MODE', 'managed')
    monkeypatch.setenv('GTT_SUBSCRIPTION_STATUS', 'active')
    monkeypatch.setenv('GTT_ENTITLEMENTS', 'core')
    with worker_app.app_context():
        db.create_all()
    with patch('app.telegram_worker.process_next_update', return_value=False) as telegram, \
            patch('app.result_analysis.jobs.process_next_run') as analysis, \
            patch('app.discord_bot.run_gateway') as discord, \
            patch('app.worker.report_instance_event'):
        result = worker_app.test_cli_runner().invoke(args=['run-worker', '--once'])
    assert result.exit_code == 0, (result.output, result.exception)
    telegram.assert_called_once_with()
    analysis.assert_not_called()
    discord.assert_not_called()


def test_standalone_worker_once_does_not_require_control_plane(worker_app, monkeypatch):
    monkeypatch.setenv('GTT_DEPLOYMENT_MODE', 'standalone')
    with worker_app.app_context():
        db.create_all()
    with patch('app.worker.report_instance_event') as report:
        result = worker_app.test_cli_runner().invoke(args=['run-worker', '--once'])
    assert result.exit_code == 0, (result.output, result.exception)
    report.assert_not_called()


@pytest.mark.parametrize('status', ['trialing', 'grace', 'payment_processing'])
def test_managed_billing_states_respect_explicit_entitlements(monkeypatch, status):
    monkeypatch.setenv('GTT_DEPLOYMENT_MODE', 'managed')
    monkeypatch.setenv('GTT_SUBSCRIPTION_STATUS', status)
    monkeypatch.setenv('GTT_ENTITLEMENTS', 'core,discord_bot')
    assert subscription_access_allowed('discord_bot')
    assert not subscription_access_allowed('result_analysis')


def test_missing_notice_migration_backs_off_without_skipping_other_maintenance(worker_app):
    def read_old_schema():
        db.session.execute(text('SELECT started_at, delivery_error FROM bst_notices'))

    with worker_app.app_context():
        db.session.execute(text('CREATE TABLE bst_notices (id INTEGER PRIMARY KEY)'))
        db.session.commit()
        with patch('app.bst_service.deliver_notices', side_effect=read_old_schema) as notices, \
                patch('app.bst_moderation.maintain_messages') as moderation, \
                patch('app.telegram_interactions.cleanup_due_interactions') as cleanup, \
                patch.object(worker_app.logger, 'error') as log:
            poll_interactions()
            poll_interactions()
        notices.assert_called_once_with()
        assert moderation.call_count == cleanup.call_count == 2
        assert log.call_args_list[0].args[1:] == ('notices', 'OperationalError', 'migration_required', 60)
        assert '2b7c8de42f19' in log.call_args_list[1].args[0]


def test_callback_lane_runs_during_analysis_and_discord_reconnect(worker_app, monkeypatch):
    from app.worker import run_worker

    monkeypatch.setenv('GTT_DEPLOYMENT_MODE', 'managed')
    monkeypatch.setenv('GTT_SUBSCRIPTION_STATUS', 'active')
    monkeypatch.setenv('GTT_ENTITLEMENTS', 'core,discord_bot,result_analysis')
    with worker_app.app_context():
        db.create_all()
    stopped, release = Event(), Event()
    analysis_started, discord_reconnecting, callback_processed = Event(), Event(), Event()

    def analysis():
        analysis_started.set()
        release.wait(10)
        return False

    def reconnect(app, stop):
        discord_reconnecting.set()
        release.wait(10)

    def process(*, callbacks_only=False):
        if callbacks_only and analysis_started.is_set() and discord_reconnecting.is_set():
            callback_processed.set()
        return False

    with patch('app.worker.Event', return_value=stopped), \
            patch('app.worker._status_tick', return_value=False), \
            patch('app.worker._analysis_tick', side_effect=analysis), \
            patch('app.discord_bot.run_gateway', side_effect=reconnect), \
            patch('app.telegram_worker.process_next_update', side_effect=process), \
            ThreadPoolExecutor(1) as pool:
        worker = pool.submit(run_worker, worker_app)
        try:
            assert analysis_started.wait(5)
            assert discord_reconnecting.wait(5)
            assert callback_processed.wait(5)
            assert not release.is_set()
        finally:
            stopped.set()
            release.set()
        worker.result(timeout=8)
