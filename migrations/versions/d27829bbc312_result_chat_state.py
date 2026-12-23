"""Shared public result reply contexts and request counters."""

import sqlalchemy as sa
from alembic import op

revision = 'd27829bbc312'
down_revision = '981f5955bf0d'
branch_labels = None
depends_on = None


def upgrade():
    op.create_table(
        'result_chat_state',
        sa.Column('key', sa.String(250), primary_key=True),
        sa.Column('expires_at', sa.DateTime(), nullable=False),
        sa.Column('requests', sa.Integer(), nullable=False),
        sa.Column('context', sa.JSON()),
    )
    op.create_index('ix_result_chat_state_expires_at', 'result_chat_state', ['expires_at'])


def downgrade():
    op.drop_table('result_chat_state')
