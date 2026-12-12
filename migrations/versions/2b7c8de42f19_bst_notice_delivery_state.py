"""Persist B/S/T notice attempt outcomes and interruption markers."""

import sqlalchemy as sa
from alembic import op

revision = '2b7c8de42f19'
down_revision = '1f0a3b6d892e'
branch_labels = None
depends_on = None


def upgrade():
    with op.batch_alter_table('bst_notices') as batch:
        batch.add_column(sa.Column('started_at', sa.DateTime()))
        batch.add_column(sa.Column('delivery_error', sa.String(60)))


def downgrade():
    with op.batch_alter_table('bst_notices') as batch:
        batch.drop_column('delivery_error')
        batch.drop_column('started_at')
