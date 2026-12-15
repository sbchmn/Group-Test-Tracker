"""Consolidate seller identities within each configured Telegram group."""

from datetime import datetime

import sqlalchemy as sa
from alembic import op

revision = '8bc2d49e1f30'
down_revision = '2b7c8de42f19'
branch_labels = None
depends_on = None


def upgrade():
    group = op.create_table(
        'bst_groups',
        sa.Column('id', sa.Integer(), primary_key=True),
        sa.Column('chat_id', sa.String(80), nullable=False, unique=True),
        sa.Column('approval_mode', sa.String(12), nullable=False, server_default='formal'),
        sa.Column('reputation_levels', sa.JSON()),
        sa.Column('sync_tags', sa.Boolean(), nullable=False, server_default=sa.false()),
        sa.Column('show_directory', sa.Boolean(), nullable=False, server_default=sa.false()),
        sa.Column('show_leaderboard', sa.Boolean(), nullable=False, server_default=sa.false()),
        sa.Column('show_strike_count', sa.Boolean(), nullable=False, server_default=sa.false()),
        sa.Column('vouch_daily_limit', sa.Integer(), nullable=False, server_default='0'),
        sa.Column('vouch_gap_minutes', sa.Integer(), nullable=False, server_default='0'),
    )
    op.create_table(
        'bst_group_delegates',
        sa.Column('group_id', sa.Integer(), sa.ForeignKey('bst_groups.id'), primary_key=True),
        sa.Column('telegram_user_id', sa.String(40), primary_key=True),
        sa.Column('permissions', sa.JSON(), nullable=False),
    )
    op.add_column('bst_topics', sa.Column('group_id', sa.Integer()))
    op.add_column('bst_vendors', sa.Column('group_id', sa.Integer()))

    conn = op.get_bind()
    topic = sa.Table('bst_topics', sa.MetaData(), autoload_with=conn)
    vendor = sa.Table('bst_vendors', sa.MetaData(), autoload_with=conn)
    event = sa.Table('bst_events', sa.MetaData(), autoload_with=conn)
    for chat_id in conn.execute(sa.select(topic.c.chat_id).distinct()).scalars().all():
        group_id = conn.execute(group.insert().values(chat_id=chat_id)).inserted_primary_key[0]
        conn.execute(topic.update().where(topic.c.chat_id == chat_id).values(group_id=group_id))
    conn.execute(vendor.update().values(group_id=sa.select(topic.c.group_id).where(
        topic.c.id == vendor.c.topic_id).scalar_subquery()))

    identities = conn.execute(sa.select(vendor.c.group_id, vendor.c.telegram_user_id)
                              .group_by(vendor.c.group_id, vendor.c.telegram_user_id)
                              .having(sa.func.count() > 1)).all()
    for group_id, uid in identities:
        records = conn.execute(vendor.select().where(
            vendor.c.group_id == group_id, vendor.c.telegram_user_id == uid
        ).order_by(vendor.c.id)).mappings().all()
        canonical = records[0]
        # Disagreement about status, approved profiles, or current applications
        # needs review before an approval can apply across the whole group.
        conflict = any(decision(row) != decision(canonical) for row in records[1:])
        for row in records:
            snapshot = {key: value.isoformat() if isinstance(value, datetime) else value
                        for key, value in row.items() if key != 'verification'}
            conn.execute(event.insert().values(
                topic_id=row['topic_id'], vendor_id=canonical['id'], action='migration_snapshot',
                details={'conflict': conflict, 'legacy_vendor': snapshot}, created_at=datetime.utcnow(),
            ))
        removed_ids = [row['id'] for row in records[1:]]
        conn.execute(event.update().where(event.c.vendor_id.in_(removed_ids)).values(vendor_id=canonical['id']))
        conn.execute(vendor.delete().where(vendor.c.id.in_(removed_ids)))
        values = {'version': max(row['version'] for row in records) + 1, 'verification': {}}
        if conflict:
            values.update(status='pending', is_approved=False, submitted_at=datetime.utcnow(),
                          reason='Previous topic records disagree. Review the migration history before deciding.')
        else:
            verified = next((row['verified_email'] for row in records
                             if row['verified_email'] and row['verified_email'] == (canonical['draft'] or {}).get('email')),
                            canonical['verified_email'])
            approved = dict(canonical['approved'] or {})
            if approved:
                approved['email_verified'] = any(row['approved'].get('email_verified') for row in records)
            values.update(verified_email=verified, approved=approved)
        conn.execute(vendor.update().where(vendor.c.id == canonical['id']).values(**values))

    with op.batch_alter_table('bst_topics') as batch:
        batch.alter_column('group_id', existing_type=sa.Integer(), nullable=False)
        batch.create_foreign_key('fk_bst_topic_group', 'bst_groups', ['group_id'], ['id'])
        batch.create_index('ix_bst_topics_group_id', ['group_id'])
    with op.batch_alter_table('bst_vendors') as batch:
        batch.alter_column('group_id', existing_type=sa.Integer(), nullable=False)
        batch.create_foreign_key('fk_bst_vendor_group', 'bst_groups', ['group_id'], ['id'])
        batch.drop_constraint('uq_bst_vendor_identity', type_='unique')
        batch.create_unique_constraint('uq_bst_group_vendor', ['group_id', 'telegram_user_id'])
        batch.add_column(sa.Column('suspended', sa.Boolean(), nullable=False, server_default=sa.false()))
        batch.add_column(sa.Column('suspended_until', sa.DateTime()))
        batch.add_column(sa.Column('tag_due_at', sa.DateTime()))
        batch.add_column(sa.Column('tag_claim_until', sa.DateTime()))
        batch.add_column(sa.Column('tag_applied', sa.String(16)))
        batch.create_index('ix_bst_vendors_tag_due_at', ['tag_due_at'])
    op.create_table(
        'bst_vouches',
        sa.Column('vendor_id', sa.Integer(), sa.ForeignKey('bst_vendors.id'), primary_key=True),
        sa.Column('voucher_id', sa.String(40), primary_key=True),
        sa.Column('state', sa.String(12), nullable=False),
        sa.Column('version', sa.Integer(), nullable=False),
    )
    op.create_table(
        'bst_cooldown_pools',
        sa.Column('id', sa.Integer(), primary_key=True),
        sa.Column('group_id', sa.Integer(), sa.ForeignKey('bst_groups.id'), nullable=False),
        sa.Column('name', sa.String(80), nullable=False),
        sa.Column('interval_minutes', sa.Integer(), nullable=False),
        sa.Column('allowance', sa.Integer(), nullable=False),
        sa.Column('rank_benefits', sa.JSON()),
        sa.UniqueConstraint('group_id', 'name', name='uq_bst_cooldown_pool_name'),
    )
    with op.batch_alter_table('bst_topics') as batch:
        batch.add_column(sa.Column('cooldown_pool_id', sa.Integer()))
        batch.create_foreign_key('fk_bst_topic_pool', 'bst_cooldown_pools', ['cooldown_pool_id'], ['id'])
    op.create_table(
        'bst_cooldown_overrides',
        sa.Column('vendor_id', sa.Integer(), sa.ForeignKey('bst_vendors.id'), primary_key=True),
        sa.Column('pool_id', sa.Integer(), sa.ForeignKey('bst_cooldown_pools.id'), primary_key=True),
        sa.Column('allowance', sa.Integer()),
        sa.Column('interval_minutes', sa.Integer()),
        sa.Column('ends_at', sa.DateTime()),
        sa.Column('reset_at', sa.DateTime()),
    )
    op.create_table(
        'bst_postings',
        sa.Column('id', sa.Integer(), primary_key=True),
        sa.Column('topic_id', sa.Integer(), sa.ForeignKey('bst_topics.id'), nullable=False),
        sa.Column('vendor_id', sa.Integer(), sa.ForeignKey('bst_vendors.id'), nullable=False),
        sa.Column('listing_key', sa.String(120), nullable=False),
        sa.Column('posted_at', sa.DateTime(), nullable=False),
        sa.Column('accepted', sa.Boolean(), nullable=False),
        sa.UniqueConstraint('topic_id', 'listing_key', name='uq_bst_posting_listing'),
    )
    op.create_index('ix_bst_posting_vendor_time', 'bst_postings', ['vendor_id', 'posted_at'])
    op.create_index('ix_bst_posting_time', 'bst_postings', ['posted_at'])
    op.create_table(
        'bst_seller_reports',
        sa.Column('id', sa.Integer(), primary_key=True),
        sa.Column('vendor_id', sa.Integer(), sa.ForeignKey('bst_vendors.id'), nullable=False),
        sa.Column('reporter_id', sa.String(40), nullable=False),
        sa.Column('open_reporter_id', sa.String(40)),
        sa.Column('description', sa.Text(), nullable=False),
        sa.Column('created_at', sa.DateTime(), nullable=False),
        sa.Column('closed_at', sa.DateTime()),
        sa.UniqueConstraint('vendor_id', 'open_reporter_id', name='uq_bst_open_report'),
    )
    op.create_index('ix_bst_seller_reports_vendor_id', 'bst_seller_reports', ['vendor_id'])
    op.create_table(
        'bst_seller_strikes',
        sa.Column('id', sa.Integer(), primary_key=True),
        sa.Column('vendor_id', sa.Integer(), sa.ForeignKey('bst_vendors.id'), nullable=False),
        sa.Column('kind', sa.String(12), nullable=False),
        sa.Column('reason', sa.Text(), nullable=False),
        sa.Column('created_at', sa.DateTime(), nullable=False),
        sa.Column('removed_at', sa.DateTime()),
    )
    op.create_index('ix_bst_seller_strikes_vendor_id', 'bst_seller_strikes', ['vendor_id'])
    op.create_index('ix_bst_event_actor_action_time', 'bst_events', ['actor_telegram_id', 'action', 'created_at'])


def decision(row):
    approved = dict(row['approved'] or {})
    approved.pop('email_verified', None)
    return row['status'], row['is_approved'], approved, row['draft']


def preview(connection):
    """Yield legacy record IDs and conflict flags without changing the database."""
    schema = sa.MetaData()
    topic = sa.Table('bst_topics', schema, autoload_with=connection)
    vendor = sa.Table('bst_vendors', schema, autoload_with=connection)
    scoped = vendor.join(topic, vendor.c.topic_id == topic.c.id)
    duplicates = connection.execute(sa.select(topic.c.chat_id, vendor.c.telegram_user_id).select_from(scoped)
                                    .group_by(topic.c.chat_id, vendor.c.telegram_user_id)
                                    .having(sa.func.count() > 1)).all()
    for chat_id, user_id in duplicates:
        rows = connection.execute(sa.select(vendor).select_from(scoped).where(
            topic.c.chat_id == chat_id, vendor.c.telegram_user_id == user_id,
        ).order_by(vendor.c.id)).mappings().all()
        if rows:
            yield [row['id'] for row in rows], any(decision(row) != decision(rows[0]) for row in rows[1:])


def downgrade():
    conn = op.get_bind()
    events = sa.table('bst_events', sa.column('action'))
    groups = sa.table('bst_groups', sa.column('approval_mode'), sa.column('sync_tags'), sa.column('reputation_levels'),
                      sa.column('show_directory'), sa.column('show_leaderboard'), sa.column('show_strike_count'),
                      sa.column('vouch_daily_limit'), sa.column('vouch_gap_minutes'))
    vouches = sa.table('bst_vouches', sa.column('vendor_id'))
    pools = sa.table('bst_cooldown_pools', sa.column('id'))
    delegates = sa.table('bst_group_delegates', sa.column('group_id'))
    reports = sa.table('bst_seller_reports', sa.column('id'))
    strikes = sa.table('bst_seller_strikes', sa.column('id'))
    if (conn.execute(sa.select(events.c.action).where(events.c.action.in_(
            ['migration_snapshot', 'suspend', 'reinstate'])).limit(1)).first()
            or conn.execute(sa.select(groups.c.approval_mode).where(sa.or_(
                groups.c.approval_mode != 'formal', groups.c.sync_tags.is_(True),
                groups.c.reputation_levels.is_not(None), groups.c.show_directory.is_(True),
                groups.c.show_leaderboard.is_(True), groups.c.show_strike_count.is_(True),
                groups.c.vouch_daily_limit > 0, groups.c.vouch_gap_minutes > 0)).limit(1)).first()
            or conn.execute(sa.select(vouches.c.vendor_id).limit(1)).first()
            or conn.execute(sa.select(pools.c.id).limit(1)).first()
            or conn.execute(sa.select(delegates.c.group_id).limit(1)).first()
            or conn.execute(sa.select(reports.c.id).limit(1)).first()
            or conn.execute(sa.select(strikes.c.id).limit(1)).first()):
        raise RuntimeError('Restore the pre-upgrade database backup to roll back consolidated seller data.')
    op.drop_table('bst_seller_strikes')
    op.drop_index('ix_bst_event_actor_action_time', table_name='bst_events')
    op.drop_table('bst_seller_reports')
    op.drop_table('bst_postings')
    op.drop_table('bst_cooldown_overrides')
    op.drop_table('bst_vouches')
    with op.batch_alter_table('bst_vendors') as batch:
        batch.drop_index('ix_bst_vendors_tag_due_at')
        batch.drop_column('tag_applied')
        batch.drop_column('tag_claim_until')
        batch.drop_column('tag_due_at')
        batch.drop_column('suspended_until')
        batch.drop_column('suspended')
        batch.drop_constraint('uq_bst_group_vendor', type_='unique')
        batch.drop_constraint('fk_bst_vendor_group', type_='foreignkey')
        batch.create_unique_constraint('uq_bst_vendor_identity', ['topic_id', 'telegram_user_id'])
        batch.drop_column('group_id')
    with op.batch_alter_table('bst_topics') as batch:
        batch.drop_constraint('fk_bst_topic_pool', type_='foreignkey')
        batch.drop_column('cooldown_pool_id')
        batch.drop_index('ix_bst_topics_group_id')
        batch.drop_constraint('fk_bst_topic_group', type_='foreignkey')
        batch.drop_column('group_id')
    op.drop_table('bst_cooldown_pools')
    op.drop_table('bst_group_delegates')
    op.drop_table('bst_groups')
