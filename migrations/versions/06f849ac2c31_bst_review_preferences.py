"""Add group-scoped B/S/T review alert preferences."""

from alembic import op
import sqlalchemy as sa


revision = '06f849ac2c31'
down_revision = 'ca1c55ce78df'
branch_labels = None
depends_on = None


def upgrade():
    op.create_table(
        'bst_review_preferences',
        sa.Column('group_id', sa.Integer(), sa.ForeignKey('bst_groups.id'), primary_key=True),
        sa.Column('telegram_user_id', sa.String(40), primary_key=True),
        sa.Column('mode', sa.String(12), nullable=False),
        sa.Column('reminder_hours', sa.Integer(), nullable=False),
        sa.Column('digest_since', sa.DateTime()),
        sa.Column('digest_due_at', sa.DateTime()),
    )
    op.create_index('ix_bst_review_preferences_digest_due_at', 'bst_review_preferences', ['digest_due_at'])


def downgrade():
    op.drop_index('ix_bst_review_preferences_digest_due_at', table_name='bst_review_preferences')
    op.drop_table('bst_review_preferences')
