"""Index stable public report identifiers."""

import sqlalchemy as sa
from alembic import op

revision = '310df331b179'
down_revision = 'd27829bbc312'
branch_labels = None
depends_on = None


def upgrade():
    op.create_table(
        'public_product_index',
        sa.Column(
            'result_id', sa.Integer(), sa.ForeignKey('public_results.id', ondelete='CASCADE'), primary_key=True
        ),
        sa.Column('version', sa.String(64), nullable=False),
        sa.Column('title', sa.String(200), nullable=False),
        sa.Column('name', sa.String(150), nullable=False),
    )
    op.create_index('ix_public_product_index_name', 'public_product_index', ['name'])


def downgrade():
    op.drop_table('public_product_index')
