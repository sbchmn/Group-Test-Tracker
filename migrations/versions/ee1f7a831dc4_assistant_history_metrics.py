"""Separate reply creation and expiry, and aggregate content-free daily AI usage."""

from alembic import op
import sqlalchemy as sa

revision = 'ee1f7a831dc4'
down_revision = '7bc328390ac3'
branch_labels = None
depends_on = None


def upgrade():
    op.add_column('result_chat_state', sa.Column('created_at', sa.DateTime(), nullable=True))
    op.create_table(
        'assistant_daily_usage',
        sa.Column('day', sa.Date(), primary_key=True),
        sa.Column('channel', sa.String(12), primary_key=True),
        *(sa.Column(key, sa.BigInteger(), nullable=False) for key in (
            'turns', 'lookups', 'misses', 'clarifications', 'fallbacks', 'ms', 'priced', 'cost_units'
        )),
    )


def downgrade():
    op.drop_table('assistant_daily_usage')
    op.drop_column('result_chat_state', 'created_at')
