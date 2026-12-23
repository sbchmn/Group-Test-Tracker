"""Administrator-maintained public bot knowledge."""

import sqlalchemy as sa
from alembic import op

revision = '7bc328390ac3'
down_revision = '310df331b179'
branch_labels = None
depends_on = None


def upgrade():
    op.create_table(
        'public_bot_facts',
        sa.Column('id', sa.Integer(), primary_key=True),
        sa.Column('body', sa.String(600), nullable=False),
        sa.Column('fingerprint', sa.String(64), nullable=False, unique=True),
        sa.Column('created_by', sa.Integer(), sa.ForeignKey('users.id', ondelete='SET NULL')),
        sa.Column('created_at', sa.DateTime(), nullable=False),
        sa.Column('updated_by', sa.Integer(), sa.ForeignKey('users.id', ondelete='SET NULL')),
        sa.Column('updated_at', sa.DateTime(), nullable=False),
        sqlite_autoincrement=True,
    )

    op.create_table(
        'bot_fact_terms',
        sa.Column('term', sa.String(80), primary_key=True),
        sa.Column(
            'fact_id', sa.Integer(), sa.ForeignKey('public_bot_facts.id', ondelete='CASCADE'), primary_key=True
        ),
    )
    op.create_index('ix_bot_fact_terms_fact_id', 'bot_fact_terms', ['fact_id'])


def downgrade():
    op.drop_table('bot_fact_terms')
    op.drop_table('public_bot_facts')
