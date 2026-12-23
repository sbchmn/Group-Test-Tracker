"""Store the state of Telegram COA result cards."""

from alembic import op
import sqlalchemy as sa


revision = '6795af08e12b'
down_revision = '06f849ac2c31'
branch_labels = None
depends_on = None


def upgrade():
    op.add_column('telegram_interactions', sa.Column('context_json', sa.JSON(), nullable=True))


def downgrade():
    op.drop_column('telegram_interactions', 'context_json')
