import tempfile
import unittest
from pathlib import Path

from sqlalchemy import inspect, text
from flask_migrate import upgrade, downgrade

from app import create_app, db
from app.models import User


class SchemaMigrationTests(unittest.TestCase):
    def setUp(self):
        self.temp_dir = tempfile.TemporaryDirectory()
        self.db_path = Path(self.temp_dir.name) / "test.db"
        self.app = create_app({
            "TESTING": True,
            "SQLALCHEMY_DATABASE_URI": f"sqlite:///{self.db_path}",
        })

    def tearDown(self):
        with self.app.app_context():
            db.session.remove()
            db.engine.dispose()
        self.temp_dir.cleanup()

    def test_database_schema_matches_current_models(self):
        with self.app.app_context():
            db.create_all()

            inspector = inspect(db.engine)
            columns = [column["name"] for column in inspector.get_columns("users")]
            participation_columns = [column["name"] for column in inspector.get_columns("participations")]
            telegram_command_columns = [column["name"] for column in inspector.get_columns("telegram_command_templates")]
            table_names = set(inspector.get_table_names())

            self.assertIn("tg_username", columns)
            self.assertIn("discord_username", columns)
            self.assertIn("discord_user_id", columns)
            self.assertIn("telegram_chat_id", columns)
            self.assertIn("telegram_user_id", columns)
            self.assertIn("is_admin", columns)
            self.assertIn("is_active", columns)
            self.assertIn("digest_frequency", columns)
            self.assertIn("digest_hourly_minute_utc", columns)
            self.assertIn("digest_daily_hour_utc", columns)
            self.assertIn("digest_last_sent_at", columns)
            self.assertIn("created_at", columns)
            self.assertIn("preferred_payment_option_id", participation_columns)
            self.assertIn("preferred_payment_snapshot", participation_columns)
            self.assertIn("payment_claimed_at", participation_columns)
            self.assertIn("payment_verified_at", participation_columns)
            self.assertIn("payment_verified_by_id", participation_columns)
            template_columns = [column["name"] for column in inspector.get_columns("notification_templates")]
            self.assertIn("is_default_payment_review", template_columns)
            self.assertIn("discord_body", template_columns)
            self.assertIn("root_body", template_columns)
            tag_columns = [column["name"] for column in inspector.get_columns("tags")]
            self.assertIn("is_active", tag_columns)
            self.assertIn("merged_into_id", tag_columns)
            self.assertIn("hidden_from_bots", tag_columns)
            self.assertIn("tags", table_names)
            self.assertIn("payment_options", table_names)
            self.assertIn("group_test_payment_options", table_names)
            self.assertIn("bot_link_tokens", table_names)
            self.assertIn("telegram_webhook_updates", table_names)
            self.assertIn("telegram_status_digest_events", table_names)
            self.assertIn("telegram_interactions", table_names)
            self.assertIn("user_digest_events", table_names)
            self.assertIn("telegram_command_templates", table_names)
            self.assertIn("telegram_command_invocations", table_names)
            self.assertIn("discord_command_invocations", table_names)
            self.assertIn("result_analysis_runs", table_names)
            self.assertIn("result_analysis_findings", table_names)
            self.assertIn("certificate_access_grants", table_names)
            self.assertIn("certificate_download_audits", table_names)
            self.assertIn("web_rate_limit_counters", table_names)
            analysis_columns = [column["name"] for column in inspector.get_columns("result_analysis_runs")]
            self.assertIn("source_sha256", analysis_columns)
            self.assertIn("lease_expires_at", analysis_columns)
            self.assertIn("provider_model", analysis_columns)
            self.assertIn("bypass_duplicate_check", analysis_columns)
            public_result_columns = [column["name"] for column in inspector.get_columns("public_results")]
            self.assertIn("publication_status", public_result_columns)
            self.assertIn("review_state_json", public_result_columns)
            self.assertIn("allow_non_private", telegram_command_columns)
            self.assertIn("allowed_chat_ids", telegram_command_columns)
            self.assertIn("allowed_thread_ids", telegram_command_columns)

    def test_latest_migration_includes_lab_name_column(self):
        migration_dir = Path(__file__).resolve().parent.parent / "migrations" / "versions"
        migration_files = sorted(migration_dir.glob("*.py"))
        self.assertTrue(migration_files)

        migration_text = "\n".join(path.read_text(encoding="utf-8") for path in migration_files)
        self.assertIn("lab_name", migration_text)
        self.assertIn("public_results", migration_text)
        self.assertIn("dashboard_hidden_group_tests", migration_text)
        self.assertIn("results_posted_at", migration_text)
        self.assertIn("denied_reason", migration_text)
        self.assertIn("telegram_chat_id", migration_text)
        self.assertIn("telegram_user_id", migration_text)
        self.assertIn("payment_options", migration_text)
        self.assertIn("group_test_payment_options", migration_text)
        self.assertIn("telegram_link_tokens", migration_text)
        self.assertIn("discord_link_tokens", migration_text)
        self.assertIn("telegram_webhook_updates", migration_text)
        self.assertIn("telegram_status_digest_events", migration_text)
        self.assertIn("digest_frequency", migration_text)
        self.assertIn("digest_hourly_minute_utc", migration_text)
        self.assertIn("digest_daily_hour_utc", migration_text)
        self.assertIn("user_digest_events", migration_text)
        self.assertIn("telegram_command_templates", migration_text)
        self.assertIn("telegram_command_invocations", migration_text)
        self.assertIn("discord_command_invocations", migration_text)
        self.assertIn("args_policy", migration_text)
        self.assertIn("rate_limit_window_seconds", migration_text)
        self.assertIn("allow_non_private", migration_text)
        self.assertIn("allowed_chat_ids", migration_text)
        self.assertIn("allowed_thread_ids", migration_text)
        self.assertIn("result_analysis_runs", migration_text)
        self.assertIn("result_analysis_findings", migration_text)
        self.assertIn("payment_claimed_at", migration_text)
        self.assertIn("payment_verified_at", migration_text)
        self.assertIn("payment_verified_by_id", migration_text)
        self.assertIn("is_default_payment_review", migration_text)
        self.assertIn("discord_body", migration_text)
        self.assertIn("root_body", migration_text)
        self.assertIn("merged_into_id", migration_text)
        self.assertIn("hidden_from_bots", migration_text)

    def test_upgrade_preserves_application_logging(self):
        migration_dir = Path(__file__).resolve().parent.parent / 'migrations'
        with self.app.app_context(), self.assertLogs(self.app.logger, level='WARNING') as logs:
            upgrade(directory=str(migration_dir))
            self.app.logger.warning('application warning after migration')
        self.assertIn('application warning after migration', logs.output[-1])

    def test_alembic_upgrade_adds_tag_retirement_fields(self):
        migration_dir = Path(__file__).resolve().parent.parent / 'migrations'
        with self.app.app_context():
            upgrade(directory=str(migration_dir))
            inspector = inspect(db.engine)
            tag_columns = {item['name'] for item in inspector.get_columns('tags')}
            self.assertIn('is_active', tag_columns)
            self.assertIn('merged_into_id', tag_columns)
            self.assertIn('hidden_from_bots', tag_columns)
            tag_indexes = {item['name'] for item in inspector.get_indexes('tags')}
            self.assertIn('ix_tags_merged_into_id', tag_indexes)

    def test_alembic_upgrade_creates_result_analysis_schema(self):
        migration_dir = Path(__file__).resolve().parent.parent / 'migrations'
        with self.app.app_context():
            upgrade(directory=str(migration_dir))
            inspector = inspect(db.engine)
            tables = set(inspector.get_table_names())
            self.assertIn('result_analysis_runs', tables)
            self.assertIn('result_analysis_findings', tables)
            self.assertIn('telegram_interactions', tables)
            interaction_columns = {item['name'] for item in inspector.get_columns('telegram_interactions')}
            self.assertIn('context_json', interaction_columns)
            self.assertTrue({'bst_topics', 'bst_vendors', 'bst_events', 'bst_notices', 'bst_conversations', 'bst_messages'}.issubset(tables))
            run_indexes = {item['name'] for item in inspector.get_indexes('result_analysis_runs')}
            self.assertIn('ix_result_analysis_status_queue', run_indexes)
            run_columns = {item['name'] for item in inspector.get_columns('result_analysis_runs')}
            self.assertIn('bypass_duplicate_check', run_columns)
            public_result_columns = {item['name'] for item in inspector.get_columns('public_results')}
            self.assertIn('publication_status', public_result_columns)
            self.assertIn('review_state_json', public_result_columns)

    def test_bst_upgrade_and_downgrade_preserve_existing_accounts(self):
        migration_dir = str(Path(__file__).resolve().parent.parent / 'migrations')
        with self.app.app_context():
            upgrade(directory=migration_dir, revision='f1a3c5e7b9d2')
            user = User(username='preserved-admin', email='preserved@example.com', password_hash='unused', is_admin=True)
            db.session.add(user)
            db.session.commit()
            user_id = user.id
            upgrade(directory=migration_dir)
            from app.models import BSTGroup, BSTTopic, BSTVendor
            topic = BSTTopic(group=BSTGroup(chat_id='-1001'), chat_id='-1001', thread_id=7, name='Migration test',
                             code='migration', options={})
            db.session.add(topic)
            db.session.flush()
            db.session.add(BSTVendor(topic_id=topic.id, group_id=topic.group_id, telegram_user_id='42',
                                     draft={}, approved={}, verification={}))
            db.session.commit()
            downgrade(directory=migration_dir, revision='f1a3c5e7b9d2')
            self.assertNotIn('bst_topics', inspect(db.engine).get_table_names())
            self.assertEqual(db.session.get(User, user_id).username, 'preserved-admin')
            upgrade(directory=migration_dir)
            self.assertEqual(db.session.get(User, user_id).username, 'preserved-admin')
            self.assertIn('bst_topics', inspect(db.engine).get_table_names())

    def test_group_bst_migration_preserves_conflicting_records_for_review(self):
        from datetime import datetime
        from sqlalchemy import MetaData, Table
        from app.models import BSTEvent, BSTVendor

        migration_dir = str(Path(__file__).resolve().parent.parent / 'migrations')
        with self.app.app_context():
            upgrade(directory=migration_dir, revision='2b7c8de42f19')
            with db.engine.begin() as conn:
                legacy_topic = Table('bst_topics', MetaData(), autoload_with=conn)
                legacy_vendor = Table('bst_vendors', MetaData(), autoload_with=conn)
                legacy_event = Table('bst_events', MetaData(), autoload_with=conn)
                for thread, status in [(1, 'approved'), (2, 'revoked')]:
                    topic_id = conn.execute(legacy_topic.insert().values(
                        chat_id='-1001', thread_id=thread, name=f'Topic {thread}', code=f'code{thread}',
                        enabled=True, options={}, version=1)).inserted_primary_key[0]
                    vendor_id = conn.execute(legacy_vendor.insert().values(
                        topic_id=topic_id, telegram_user_id='42', status=status, is_approved=status == 'approved',
                        draft={'vendor_name': 'Seller'}, approved={'vendor_name': 'Seller'}, verification={},
                        version=1, created_at=datetime.utcnow())).inserted_primary_key[0]
                    conn.execute(legacy_event.insert().values(
                        topic_id=topic_id, vendor_id=vendor_id, action=status, details={},
                        created_at=datetime.utcnow()))

            preview = self.app.test_cli_runner().invoke(args=['preview-bst-migration'])
            self.assertEqual(preview.exit_code, 0, preview.output)
            self.assertIn('1 duplicate identities and 1 conflicts.', preview.output)
            upgrade(directory=migration_dir)
            vendor = BSTVendor.query.one()
            self.assertEqual(vendor.status, 'pending')
            self.assertFalse(vendor.is_approved)
            events = BSTEvent.query.filter_by(vendor_id=vendor.id).all()
            self.assertEqual({event.action for event in events}, {'approved', 'revoked', 'migration_snapshot'})
            self.assertEqual({event.details['legacy_vendor']['status'] for event in events
                              if event.action == 'migration_snapshot'}, {'approved', 'revoked'})

    def test_bst_conformance_upgrade_preserves_existing_suspension_grant_and_notice(self):
        from datetime import datetime, timedelta
        from sqlalchemy import MetaData, Table
        from app.models import BSTGroupDelegate, BSTNotice, BSTSuspension, BSTVendor

        migration_dir = str(Path(__file__).resolve().parent.parent / 'migrations')
        now = datetime.utcnow().replace(microsecond=0)
        with self.app.app_context():
            upgrade(directory=migration_dir, revision='8bc2d49e1f30')
            with db.engine.begin() as conn:
                metadata = MetaData()
                groups = Table('bst_groups', metadata, autoload_with=conn)
                topics = Table('bst_topics', metadata, autoload_with=conn)
                sellers = Table('bst_vendors', metadata, autoload_with=conn)
                events = Table('bst_events', metadata, autoload_with=conn)
                notices = Table('bst_notices', metadata, autoload_with=conn)
                delegates = Table('bst_group_delegates', metadata, autoload_with=conn)
                gid = conn.execute(groups.insert().values(chat_id='-10042')).inserted_primary_key[0]
                tid = conn.execute(topics.insert().values(group_id=gid, chat_id='-10042', thread_id=7, name='Test',
                                                        code='legacy-posting', enabled=True, options={}, version=1)).inserted_primary_key[0]
                sid = conn.execute(sellers.insert().values(
                    group_id=gid, topic_id=tid, telegram_user_id='42', status='approved', is_approved=True,
                    draft={}, approved={'vendor_name': 'Vendor'}, verification={}, created_at=now, version=1,
                    suspended=True, suspended_until=now + timedelta(days=1), tag_applied='Suspended',
                )).inserted_primary_key[0]
                conn.execute(events.insert().values(topic_id=tid, vendor_id=sid, action='approve', details={}, created_at=now))
                eid = conn.execute(events.insert().values(topic_id=tid, vendor_id=sid, action='suspend',
                    details={'reason': 'Existing restriction'}, created_at=now)).inserted_primary_key[0]
                conn.execute(notices.insert().values(event_id=eid, recipient='tg:42', subject='Legacy', body='Body',
                                                    attempts=1, complete=False, next_attempt_at=now))
                conn.execute(delegates.insert().values(group_id=gid, telegram_user_id='43', permissions=['sellers']))
            upgrade(directory=migration_dir)
            seller = db.session.get(BSTVendor, sid)
            self.assertEqual(seller.approved_at, now)
            self.assertEqual(seller.tag_confirmed, 'Suspended')
            self.assertEqual(BSTSuspension.query.one().ends_at, now + timedelta(days=1))
            self.assertEqual(BSTNotice.query.one().attempts, 1)
            self.assertEqual(db.session.get(BSTGroupDelegate, (gid, '43')).permissions, ['sellers'])
            preferences = inspect(db.engine).get_pk_constraint('bst_review_preferences')
            self.assertEqual(preferences['constrained_columns'], ['group_id', 'telegram_user_id'])

    def test_alembic_upgrade_adds_payment_review_fields(self):
        migration_dir = Path(__file__).resolve().parent.parent / 'migrations'
        with self.app.app_context():
            upgrade(directory=str(migration_dir))
            inspector = inspect(db.engine)
            participation_columns = {item['name'] for item in inspector.get_columns('participations')}
            self.assertIn('payment_claimed_at', participation_columns)
            self.assertIn('payment_verified_at', participation_columns)
            self.assertIn('payment_verified_by_id', participation_columns)
            template_columns = {item['name'] for item in inspector.get_columns('notification_templates')}
            self.assertIn('is_default_payment_review', template_columns)

    def test_certificate_backfill_retains_shared_keys_and_matches_analysis_owner(self):
        from app.models import GroupTest, PublicResult, ResultAttachment
        migration_dir = str(Path(__file__).resolve().parent.parent / 'migrations')
        with self.app.app_context():
            upgrade(directory=migration_dir, revision='57b51ec9bd31')
            admin = User(username='certificate-admin', email='certificate-admin@example.com',
                         password_hash='unused', is_admin=True)
            db.session.add(admin)
            db.session.flush()
            test = GroupTest(title='Private test', created_by=admin.id, results_image_key='shared.pdf')
            result = PublicResult(title='Public report', created_by=admin.id, results_image_key='shared.pdf')
            db.session.add_all([test, result])
            db.session.flush()
            test_id, result_id = test.id, result.id
            db.session.execute(text(
                "INSERT INTO result_analysis_runs (group_test_id, source_kind, source_reference, provider,"
                " provider_model, schema_version, bypass_duplicate_check, status, attempt_count, max_attempts,"
                " queued_at, created_at) VALUES (:id, 'upload', 'shared.pdf', 'openai', 'test', '1', 0,"
                " 'needs_review', 1, 3, CURRENT_TIMESTAMP, CURRENT_TIMESTAMP)"
            ), {'id': test_id})
            db.session.commit()
            upgrade(directory=migration_dir, revision='1f0a3b6d892e')
            private_file = ResultAttachment.query.filter_by(group_test_id=test_id).one()
            public_file = ResultAttachment.query.filter_by(public_result_id=result_id).one()
            self.assertEqual(private_file.storage_key, public_file.storage_key)
            self.assertEqual(db.session.scalar(text('SELECT attachment_id FROM result_analysis_runs')), private_file.id)
            db.session.remove()
            downgrade(directory=migration_dir, revision='57b51ec9bd31')
            self.assertNotIn('result_attachments', inspect(db.engine).get_table_names())
            self.assertEqual(db.session.get(GroupTest, test_id).results_image_key, 'shared.pdf')
            self.assertEqual(db.session.get(PublicResult, result_id).results_image_key, 'shared.pdf')

    def test_alembic_upgrade_merges_link_tokens_without_losing_rows(self):
        """Rows in both per-provider tables must survive the merge with their provider tagged."""
        migration_dir = Path(__file__).resolve().parent.parent / 'migrations'
        with self.app.app_context():
            upgrade(directory=str(migration_dir), revision='e2f5a8c3b7d1')
            tables = set(inspect(db.engine).get_table_names())
            self.assertIn('telegram_link_tokens', tables)
            self.assertIn('discord_link_tokens', tables)

            # The ORM model knows about users.root_user_id, which does not exist at
            # this revision, so the fixture row is written in raw SQL.
            db.session.execute(text(
                "INSERT INTO users (username, email, password_hash, is_admin, is_active,"
                " receive_group_test_notifications, notification_channel, digest_frequency,"
                " digest_hourly_minute_utc, digest_daily_hour_utc, session_epoch, created_at)"
                " VALUES ('linker', 'linker@example.test', 'hash', 1, 1, 1, 'email',"
                " 'off', 0, 9, 0, '2026-01-01 00:00:00')"
            ))
            db.session.commit()
            user_id = db.session.execute(text(
                "SELECT id FROM users WHERE username = 'linker'"
            )).scalar_one()

            db.session.execute(text(
                "INSERT INTO telegram_link_tokens (user_id, token, expires_at, used_at, created_at)"
                " VALUES (:uid, 'tg-token', '2099-01-01 00:00:00', NULL, '2026-01-01 00:00:00')"
            ), {'uid': user_id})
            db.session.execute(text(
                "INSERT INTO discord_link_tokens (user_id, token, expires_at, used_at, created_at)"
                " VALUES (:uid, 'dc-token', '2099-01-01 00:00:00', '2026-01-02 00:00:00', '2026-01-01 00:00:00')"
            ), {'uid': user_id})
            db.session.commit()

            upgrade(directory=str(migration_dir))

            tables = set(inspect(db.engine).get_table_names())
            self.assertNotIn('telegram_link_tokens', tables)
            self.assertNotIn('discord_link_tokens', tables)

            rows = db.session.execute(text(
                "SELECT provider, token, used_at FROM bot_link_tokens ORDER BY provider"
            )).fetchall()
            self.assertEqual([(row[0], row[1]) for row in rows], [('discord', 'dc-token'), ('telegram', 'tg-token')])
            used_at = {row[0]: row[2] for row in rows}
            self.assertIsNone(used_at['telegram'], 'unconsumed token must stay usable')
            self.assertIsNotNone(used_at['discord'], 'consumed token must stay consumed')
            db.session.rollback()

    def test_alembic_upgrade_survives_the_same_token_in_both_legacy_tables(self):
        """The legacy tables were each UNIQUE(token) but never jointly so.

        A global UNIQUE(token) on the merge target made the second INSERT abort the
        upgrade, and because SQLite/MySQL do not roll back DDL the orphan table then
        made every retry die on "table already exists".
        """
        migration_dir = Path(__file__).resolve().parent.parent / 'migrations'
        with self.app.app_context():
            upgrade(directory=str(migration_dir), revision='e2f5a8c3b7d1')
            db.session.execute(text(
                "INSERT INTO users (username, email, password_hash, is_admin, is_active,"
                " receive_group_test_notifications, notification_channel, digest_frequency,"
                " digest_hourly_minute_utc, digest_daily_hour_utc, session_epoch, created_at)"
                " VALUES ('shared', 'shared@example.test', 'hash', 1, 1, 1, 'email',"
                " 'off', 0, 9, 0, '2026-01-01 00:00:00')"
            ))
            db.session.commit()
            user_id = db.session.execute(text(
                "SELECT id FROM users WHERE username = 'shared'"
            )).scalar_one()
            for table in ('telegram_link_tokens', 'discord_link_tokens'):
                db.session.execute(text(
                    f"INSERT INTO {table} (user_id, token, expires_at, used_at, created_at)"
                    " VALUES (:uid, 'SAME-TOKEN', '2099-01-01 00:00:00', NULL, '2026-01-01 00:00:00')"
                ), {'uid': user_id})
            db.session.commit()

            upgrade(directory=str(migration_dir))

            rows = db.session.execute(text(
                "SELECT provider, token FROM bot_link_tokens ORDER BY provider"
            )).fetchall()
            self.assertEqual(
                [(row[0], row[1]) for row in rows],
                [('discord', 'SAME-TOKEN'), ('telegram', 'SAME-TOKEN')],
            )
            db.session.rollback()

    def test_alembic_upgrade_adds_provider_notification_bodies(self):
        migration_dir = Path(__file__).resolve().parent.parent / 'migrations'
        with self.app.app_context():
            upgrade(directory=str(migration_dir))
            inspector = inspect(db.engine)
            template_columns = {item['name'] for item in inspector.get_columns('notification_templates')}
            self.assertIn('discord_body', template_columns)
            self.assertIn('root_body', template_columns)


if __name__ == "__main__":
    unittest.main()
