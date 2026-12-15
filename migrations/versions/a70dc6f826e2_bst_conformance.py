"""Add versioned B/S/T settings and durable moderation and synchronization state."""

import sqlalchemy as sa
from alembic import op


revision = 'a70dc6f826e2'
down_revision = '8bc2d49e1f30'
branch_labels = None
depends_on = None


def upgrade():
    conn = op.get_bind()
    for table, foreign, foreign_id in (
        ('bst_topics', 'bst_cooldown_pools', 'cooldown_pool_id'),
        ('bst_vendors', 'bst_topics', 'topic_id'),
    ):
        metadata = sa.MetaData()
        owner = sa.Table(table, metadata, autoload_with=conn)
        target = sa.Table(foreign, metadata, autoload_with=conn)
        mismatch = sa.select(owner.c.id).select_from(owner.join(target, owner.c[foreign_id] == target.c.id)).where(
            owner.c.group_id != target.c.group_id).limit(1)
        if conn.execute(mismatch).first():
            raise RuntimeError(f'Reconcile cross-group relationships in {table} before upgrading.')
    metadata = sa.MetaData()
    posting = sa.Table('bst_postings', metadata, autoload_with=conn)
    topic = sa.Table('bst_topics', metadata, autoload_with=conn)
    seller = sa.Table('bst_vendors', metadata, autoload_with=conn)
    if conn.execute(sa.select(posting.c.id).select_from(posting.join(topic, posting.c.topic_id == topic.c.id).join(
            seller, posting.c.vendor_id == seller.c.id)).where(topic.c.group_id != seller.c.group_id).limit(1)).first():
        raise RuntimeError('Reconcile cross-group posting history before upgrading.')
    op.add_column('bst_groups', sa.Column('tag_conflict_policy', sa.String(12), server_default='preserve', nullable=False))
    op.add_column('bst_groups', sa.Column('application_definition', sa.JSON()))
    op.add_column('bst_groups', sa.Column('application_revision', sa.Integer(), server_default='1', nullable=False))
    op.add_column('bst_groups', sa.Column('strike_policy', sa.JSON()))
    op.add_column('bst_groups', sa.Column('show_strike_summaries', sa.Boolean(), server_default=sa.false(), nullable=False))
    op.add_column('bst_groups', sa.Column('vouch_observed_days', sa.Integer(), server_default='0', nullable=False))
    op.add_column('bst_groups', sa.Column('vouch_allow_unknown', sa.Boolean(), server_default=sa.true(), nullable=False))
    op.create_table(
        'bst_membership_observations',
        sa.Column('group_id', sa.Integer(), sa.ForeignKey('bst_groups.id'), primary_key=True),
        sa.Column('telegram_user_id', sa.String(40), primary_key=True),
        sa.Column('observed_at', sa.DateTime(), nullable=False),
        sa.Column('active_since', sa.DateTime()),
    )
    op.add_column('bst_vendors', sa.Column('tag_desired', sa.String(16)))
    op.add_column('bst_vendors', sa.Column('tag_confirmed', sa.String(16)))
    op.add_column('bst_vendors', sa.Column('tag_sync_status', sa.String(40)))
    op.add_column('bst_vendors', sa.Column('tag_synced_at', sa.DateTime()))
    op.add_column('bst_vendors', sa.Column('tag_sync_version', sa.Integer(), server_default='0', nullable=False))
    op.add_column('bst_vendors', sa.Column('application_revision', sa.Integer()))
    op.add_column('bst_vendors', sa.Column('approved_at', sa.DateTime()))
    op.add_column('bst_seller_reports', sa.Column('category', sa.String(24), server_default='other', nullable=False))
    op.add_column('bst_seller_reports', sa.Column('evidence', sa.Text()))
    op.add_column('bst_seller_reports', sa.Column('state', sa.String(20), server_default='open', nullable=False))
    op.add_column('bst_seller_reports', sa.Column('resolution', sa.String(24)))
    op.add_column('bst_seller_reports', sa.Column('information_request', sa.Text()))
    op.add_column('bst_seller_reports', sa.Column('information_response', sa.Text()))
    op.add_column('bst_seller_strikes', sa.Column('category', sa.String(24), server_default='other', nullable=False))
    op.add_column('bst_seller_strikes', sa.Column('severity', sa.String(12), server_default='standard', nullable=False))
    op.add_column('bst_seller_strikes', sa.Column('expires_at', sa.DateTime()))
    op.add_column('bst_seller_strikes', sa.Column('moderator_telegram_id', sa.String(40)))
    op.add_column('bst_seller_strikes', sa.Column('moderator_gtm_id', sa.Integer()))
    with op.batch_alter_table('bst_seller_strikes') as batch:
        batch.add_column(sa.Column('related_topic_id', sa.Integer()))
        batch.create_foreign_key('fk_bst_strike_topic', 'bst_topics', ['related_topic_id'], ['id'])
    op.add_column('bst_seller_strikes', sa.Column('related_message_id', sa.String(40)))
    op.add_column('bst_seller_strikes', sa.Column('evidence', sa.Text()))
    op.add_column('bst_seller_strikes', sa.Column('public_summary', sa.String(300)))
    suspensions = op.create_table(
        'bst_suspensions',
        sa.Column('id', sa.Integer(), primary_key=True),
        sa.Column('vendor_id', sa.Integer(), sa.ForeignKey('bst_vendors.id'), nullable=False),
        sa.Column('reason', sa.Text(), nullable=False),
        sa.Column('begins_at', sa.DateTime(), nullable=False),
        sa.Column('ends_at', sa.DateTime()),
        sa.Column('lifted_at', sa.DateTime()),
    )
    op.create_index('ix_bst_suspensions_vendor_id', 'bst_suspensions', ['vendor_id'])
    vendor = sa.table('bst_vendors', sa.column('id'), sa.column('suspended'), sa.column('suspended_until'),
                      sa.column('reason'), sa.column('created_at'), sa.column('approved_at'), sa.column('tag_confirmed'),
                      sa.column('tag_applied'))
    report = sa.table('bst_seller_reports', sa.column('state'), sa.column('closed_at'))
    event = sa.table('bst_events', sa.column('vendor_id'), sa.column('action'), sa.column('created_at'))
    conn.execute(suspensions.insert().from_select(['vendor_id', 'reason', 'begins_at', 'ends_at'], sa.select(
        vendor.c.id, sa.func.coalesce(vendor.c.reason, 'Migrated suspension'),
        sa.func.coalesce(sa.select(sa.func.max(event.c.created_at)).where(
            event.c.vendor_id == vendor.c.id, event.c.action == 'suspend').scalar_subquery(), vendor.c.created_at),
        vendor.c.suspended_until,
    ).where(vendor.c.suspended.is_(True))))
    conn.execute(vendor.update().values(
        approved_at=sa.select(sa.func.min(event.c.created_at)).where(
            event.c.vendor_id == vendor.c.id, event.c.action.in_(['approve', 'preapprove'])).scalar_subquery(),
        tag_confirmed=vendor.c.tag_applied,
    ))
    conn.execute(report.update().where(report.c.closed_at.is_not(None)).values(state='resolved'))
    op.add_column('bst_postings', sa.Column('group_id', sa.Integer()))
    topics = sa.table('bst_topics', sa.column('id'), sa.column('group_id'))
    postings = sa.table('bst_postings', sa.column('topic_id'), sa.column('group_id'))
    conn.execute(postings.update().values(group_id=sa.select(topics.c.group_id).where(
        topics.c.id == postings.c.topic_id).scalar_subquery()))
    with op.batch_alter_table('bst_cooldown_pools') as batch:
        batch.create_unique_constraint('uq_bst_pool_group_id', ['group_id', 'id'])
    with op.batch_alter_table('bst_topics') as batch:
        batch.create_unique_constraint('uq_bst_topic_group_id', ['group_id', 'id'])
        batch.create_foreign_key('fk_bst_topic_pool_group', 'bst_cooldown_pools',
                                 ['group_id', 'cooldown_pool_id'], ['group_id', 'id'])
    with op.batch_alter_table('bst_vendors') as batch:
        batch.create_unique_constraint('uq_bst_vendor_group_id', ['group_id', 'id'])
        batch.create_foreign_key('fk_bst_vendor_topic_group', 'bst_topics', ['group_id', 'topic_id'], ['group_id', 'id'])
    with op.batch_alter_table('bst_postings') as batch:
        batch.alter_column('group_id', existing_type=sa.Integer(), nullable=False)
        batch.create_foreign_key('fk_bst_posting_topic_group', 'bst_topics', ['group_id', 'topic_id'], ['group_id', 'id'])
        batch.create_foreign_key('fk_bst_posting_vendor_group', 'bst_vendors', ['group_id', 'vendor_id'], ['group_id', 'id'])


def downgrade():
    conn = op.get_bind()
    event = sa.table('bst_events', sa.column('action'))
    if conn.execute(sa.select(event.c.action).where(event.c.action.in_(
            ['application_definition', 'strike_policy', 'report_information_requested', 'report_information_received',
             'tag_configuration', 'tag_resync', 'suspend', 'seller_report_closed', 'seller_strike']
        )).limit(1)).first():
        raise RuntimeError('Restore the pre-conformance backup to roll back a database with B/S/T moderation or configuration history.')
    op.drop_table('bst_suspensions')
    op.drop_table('bst_membership_observations')
    with op.batch_alter_table('bst_postings') as batch:
        batch.drop_constraint('fk_bst_posting_topic_group', type_='foreignkey')
        batch.drop_constraint('fk_bst_posting_vendor_group', type_='foreignkey')
        batch.drop_column('group_id')
    with op.batch_alter_table('bst_vendors') as batch:
        batch.drop_constraint('fk_bst_vendor_topic_group', type_='foreignkey')
        batch.drop_constraint('uq_bst_vendor_group_id', type_='unique')
    with op.batch_alter_table('bst_topics') as batch:
        batch.drop_constraint('fk_bst_topic_pool_group', type_='foreignkey')
        batch.drop_constraint('uq_bst_topic_group_id', type_='unique')
    with op.batch_alter_table('bst_cooldown_pools') as batch:
        batch.drop_constraint('uq_bst_pool_group_id', type_='unique')
    for table, columns in {
        'bst_seller_strikes': ['public_summary', 'evidence', 'related_message_id', 'related_topic_id', 'moderator_gtm_id',
                               'moderator_telegram_id', 'expires_at', 'severity', 'category'],
        'bst_seller_reports': ['information_response', 'information_request', 'resolution', 'state', 'evidence', 'category'],
        'bst_vendors': ['approved_at', 'application_revision', 'tag_sync_version', 'tag_synced_at', 'tag_sync_status',
                        'tag_confirmed', 'tag_desired'],
        'bst_groups': ['strike_policy', 'application_revision', 'application_definition', 'tag_conflict_policy',
                       'vouch_allow_unknown', 'vouch_observed_days', 'show_strike_summaries'],
    }.items():
        with op.batch_alter_table(table) as batch:
            if table == 'bst_seller_strikes':
                batch.drop_constraint('fk_bst_strike_topic', type_='foreignkey')
            for column in columns:
                batch.drop_column(column)
