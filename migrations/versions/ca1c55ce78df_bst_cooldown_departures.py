"""Preserve rolling cooldown history when a topic leaves a pool."""

import sqlalchemy as sa
from alembic import op


revision = 'ca1c55ce78df'
down_revision = 'a70dc6f826e2'
branch_labels = None
depends_on = None


def upgrade():
    op.create_table(
        'bst_cooldown_departures',
        sa.Column('group_id', sa.Integer(), primary_key=True),
        sa.Column('topic_id', sa.Integer(), primary_key=True),
        sa.Column('pool_id', sa.Integer(), primary_key=True),
        sa.Column('through_at', sa.DateTime(), nullable=False),
        sa.ForeignKeyConstraint(['group_id', 'topic_id'], ['bst_topics.group_id', 'bst_topics.id'],
                                name='fk_bst_departure_topic'),
        sa.ForeignKeyConstraint(['group_id', 'pool_id'], ['bst_cooldown_pools.group_id', 'bst_cooldown_pools.id'],
                                name='fk_bst_departure_pool'),
    )


def downgrade():
    departures = sa.table('bst_cooldown_departures', sa.column('through_at', sa.DateTime()))
    if op.get_bind().execute(sa.select(departures.c.through_at).limit(1)).first():
        raise RuntimeError('Restore the pre-upgrade backup to roll back after a B/S/T cooldown pool reassignment.')
    op.drop_table('bst_cooldown_departures')
