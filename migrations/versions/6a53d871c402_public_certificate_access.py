"""Store revocable certificate grants and original download audit events."""

from alembic import op
import sqlalchemy as sa


revision = '6a53d871c402'
down_revision = '6795af08e12b'
branch_labels = None
depends_on = None


def upgrade():
    op.create_table(
        'certificate_access_grants',
        sa.Column('id', sa.String(43), primary_key=True),
        sa.Column('viewer', sa.String(80), nullable=False),
        sa.Column('expires_at', sa.DateTime(), nullable=False),
    )
    op.create_index('ix_certificate_access_grants_expires_at', 'certificate_access_grants', ['expires_at'])
    op.create_table(
        'certificate_download_audits',
        sa.Column('id', sa.Integer(), primary_key=True),
        sa.Column('admin_id', sa.Integer(), nullable=False),
        sa.Column('public_result_id', sa.Integer(), nullable=False),
        sa.Column('attachment_id', sa.Integer(), nullable=True),
        sa.Column('source_version', sa.String(64), nullable=False),
        sa.Column('downloaded_at', sa.DateTime(), nullable=False),
    )


def downgrade():
    op.drop_table('certificate_download_audits')
    op.drop_index('ix_certificate_access_grants_expires_at', table_name='certificate_access_grants')
    op.drop_table('certificate_access_grants')
