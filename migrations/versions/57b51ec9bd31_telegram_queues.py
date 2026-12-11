"""Add persistent Telegram inbox, delivery work, and digest scheduling."""

from alembic import op
import sqlalchemy as sa
from sqlalchemy.dialects.mysql import DATETIME, MEDIUMBLOB

revision = '57b51ec9bd31'
down_revision = 'af47f9345d81'
branch_labels = None
depends_on = None

_DATETIME = sa.DateTime().with_variant(DATETIME(fsp=6), 'mysql', 'mariadb')


def _queue_columns():
    return (
        sa.Column('state', sa.String(20), nullable=False),
        sa.Column('attempts', sa.Integer(), nullable=False),
        sa.Column('available_at', _DATETIME, nullable=False),
        sa.Column('expires_at', _DATETIME, nullable=False),
        sa.Column('finished_at', _DATETIME, nullable=True, index=True),
        sa.Column('error', sa.String(60), nullable=True),
    )


def upgrade():
    op.create_table(
        'telegram_inbox', sa.Column('id', sa.Integer(), primary_key=True),
        sa.Column('bot_id', sa.String(20), nullable=False),
        sa.Column('update_id', sa.BigInteger(), nullable=False),
        sa.Column('lane', sa.String(80), nullable=False),
        sa.Column('priority', sa.SmallInteger(), nullable=False),
        sa.Column('payload', sa.LargeBinary().with_variant(MEDIUMBLOB(), 'mysql', 'mariadb')),
        sa.Column('origin', sa.String(500), nullable=False),
        *_queue_columns(),
        sa.UniqueConstraint('bot_id', 'update_id', name='uq_telegram_inbox_bot_update'),
    )
    op.create_index('ix_telegram_inbox_due', 'telegram_inbox', ['state', 'available_at', 'priority'])
    op.create_index('ix_telegram_inbox_lane', 'telegram_inbox', ['bot_id', 'lane', 'state', 'id'])
    op.create_table(
        'telegram_deliveries', sa.Column('id', sa.Integer(), primary_key=True),
        sa.Column('event_key', sa.String(120), nullable=False),
        sa.Column('provider', sa.String(10), nullable=False),
        sa.Column('destination', sa.String(160), nullable=False),
        sa.Column('part', sa.Integer(), nullable=False),
        sa.Column('payload', sa.JSON()),
        sa.Column('created_at', _DATETIME, nullable=False),
        sa.Column('message_id', sa.String(40)),
        *_queue_columns(),
        sa.UniqueConstraint('event_key', 'provider', 'part', name='uq_telegram_delivery_event_part'),
    )
    op.create_index('ix_telegram_delivery_due', 'telegram_deliveries', ['state', 'available_at'])
    with op.batch_alter_table('telegram_status_digest_events') as batch:
        batch.add_column(sa.Column('due_at', _DATETIME))
        batch.add_column(sa.Column('delivery_key', sa.String(120)))
        batch.add_column(sa.Column('targets', sa.JSON()))
        batch.create_index('ix_telegram_status_digest_events_due_at', ['due_at'])
        batch.create_index('ix_telegram_status_digest_events_delivery_key', ['delivery_key'])


def downgrade():
    with op.batch_alter_table('telegram_status_digest_events') as batch:
        batch.drop_index('ix_telegram_status_digest_events_delivery_key')
        batch.drop_index('ix_telegram_status_digest_events_due_at')
        batch.drop_column('delivery_key')
        batch.drop_column('due_at')
        batch.drop_column('targets')
    op.drop_table('telegram_deliveries')
    op.drop_table('telegram_inbox')
