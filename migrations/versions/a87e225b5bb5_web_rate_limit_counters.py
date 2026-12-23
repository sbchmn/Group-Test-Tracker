"""Add shared web rate-limit counters to the tenant database."""

from alembic import op
import sqlalchemy as sa


revision = 'a87e225b5bb5'
down_revision = '6a53d871c402'
branch_labels = None
depends_on = None


def upgrade():
    op.create_table(
        'web_rate_limit_counters',
        sa.Column('key', sa.String(64), primary_key=True),
        sa.Column('hits', sa.BigInteger(), nullable=False),
        sa.Column('expires_at', sa.BigInteger(), nullable=False),
    )
    op.create_index('ix_web_rate_limit_counters_expires_at', 'web_rate_limit_counters', ['expires_at'])


def downgrade():
    op.drop_index('ix_web_rate_limit_counters_expires_at', table_name='web_rate_limit_counters')
    op.drop_table('web_rate_limit_counters')
