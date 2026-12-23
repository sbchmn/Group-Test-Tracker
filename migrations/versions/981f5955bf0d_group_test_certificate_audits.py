"""Record original downloads for Group Test certificates."""

from alembic import op
import sqlalchemy as sa


revision = '981f5955bf0d'
down_revision = 'a87e225b5bb5'
branch_labels = None
depends_on = None


def upgrade():
    with op.batch_alter_table('certificate_download_audits') as batch:
        batch.add_column(sa.Column('group_test_id', sa.Integer(), nullable=True))
        batch.alter_column('public_result_id', existing_type=sa.Integer(), nullable=True)
        batch.create_check_constraint(
            'ck_certificate_audit_exactly_one_target',
            '(group_test_id IS NOT NULL AND public_result_id IS NULL) OR '
            '(group_test_id IS NULL AND public_result_id IS NOT NULL)',
        )


def downgrade():
    # The earlier schema can only represent audit rows for Public Results.
    op.execute(sa.text('DELETE FROM certificate_download_audits WHERE group_test_id IS NOT NULL'))
    with op.batch_alter_table('certificate_download_audits') as batch:
        batch.drop_constraint('ck_certificate_audit_exactly_one_target', type_='check')
        batch.drop_column('group_test_id')
        batch.alter_column('public_result_id', existing_type=sa.Integer(), nullable=False)
