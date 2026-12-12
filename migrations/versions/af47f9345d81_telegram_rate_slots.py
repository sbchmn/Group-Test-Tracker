"""Share Telegram API rate reservations across application workers.

Revision ID: af47f9345d81
Revises: a2b4c6d8e0f2
"""

from alembic import op
import sqlalchemy as sa


revision = 'af47f9345d81'
down_revision = 'a2b4c6d8e0f2'
branch_labels = None
depends_on = None


def upgrade():
    op.create_table(
        'telegram_rate_slots',
        sa.Column('bot_id', sa.String(20), primary_key=True),
        sa.Column('scope', sa.String(80), primary_key=True),
        sa.Column('available_at', sa.Double(), nullable=False),
    )


def downgrade():
    op.drop_table('telegram_rate_slots')
