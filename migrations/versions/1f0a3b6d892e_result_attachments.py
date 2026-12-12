"""Support multiple certificates and retain existing file references."""

import sqlalchemy as sa
from alembic import op

revision = '1f0a3b6d892e'
down_revision = '57b51ec9bd31'
branch_labels = None
depends_on = None


def upgrade():
    attachments = op.create_table(
        'result_attachments',
        sa.Column('id', sa.Integer(), primary_key=True),
        sa.Column('group_test_id', sa.Integer(), sa.ForeignKey('group_tests.id', ondelete='CASCADE'), index=True),
        sa.Column('public_result_id', sa.Integer(), sa.ForeignKey('public_results.id', ondelete='CASCADE'), index=True),
        sa.Column('storage_key', sa.String(500), nullable=False),
        sa.Column('label', sa.String(200), nullable=False),
        sa.Column('original_filename', sa.String(200)),
        sa.Column('size_bytes', sa.Integer()),
        sa.Column('sha256', sa.String(64)),
        sa.Column('position', sa.Integer(), nullable=False),
        sa.Column('uploaded_by_id', sa.Integer(), sa.ForeignKey('users.id', ondelete='SET NULL')),
        sa.Column('created_at', sa.DateTime(), nullable=False),
        sa.Column('removed_at', sa.DateTime()),
        sa.Column('purged_at', sa.DateTime()),
        sa.CheckConstraint(
            '(group_test_id IS NOT NULL AND public_result_id IS NULL) OR '
            '(group_test_id IS NULL AND public_result_id IS NOT NULL)',
            name='ck_result_attachment_exactly_one_target',
        ),
    )
    for table_name, owner in (('group_tests', 'group_test_id'), ('public_results', 'public_result_id')):
        target = sa.table(table_name, sa.column('id'), sa.column('results_image_key'))
        op.execute(attachments.insert().from_select(
            [owner, 'storage_key', 'label', 'position', 'created_at'],
            sa.select(target.c.id, target.c.results_image_key, sa.literal('Original certificate'),
                      sa.literal(0), sa.func.current_timestamp()).where(target.c.results_image_key != ''),
        ))
    with op.batch_alter_table('result_analysis_runs') as batch:
        batch.add_column(sa.Column('attachment_id', sa.Integer()))
        batch.create_foreign_key('fk_analysis_attachment', 'result_attachments', ['attachment_id'], ['id'], ondelete='SET NULL')
        batch.create_index('ix_result_analysis_runs_attachment_id', ['attachment_id'])
    runs = sa.table('result_analysis_runs', sa.column('group_test_id'), sa.column('public_result_id'),
                    sa.column('source_kind'), sa.column('source_reference'), sa.column('attachment_id'))
    source_attachment = sa.select(attachments.c.id).where(
        attachments.c.storage_key == runs.c.source_reference,
        sa.or_(attachments.c.group_test_id == runs.c.group_test_id,
               attachments.c.public_result_id == runs.c.public_result_id),
    ).scalar_subquery()
    op.execute(runs.update().where(runs.c.source_kind == 'upload').values(attachment_id=source_attachment))
    op.create_table(
        'result_file_deletions',
        sa.Column('id', sa.Integer(), primary_key=True),
        sa.Column('storage_key', sa.String(500), nullable=False, index=True),
        sa.Column('attempted_at', sa.DateTime()),
    )


def downgrade():
    with op.batch_alter_table('result_analysis_runs') as batch:
        batch.drop_constraint('fk_analysis_attachment', type_='foreignkey')
        batch.drop_index('ix_result_analysis_runs_attachment_id')
        batch.drop_column('attachment_id')
    op.drop_table('result_file_deletions')
    op.drop_table('result_attachments')
