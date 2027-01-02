"""Remove Discord retry state while keeping mission thread mappings."""

import sqlalchemy as sa
from alembic import op

revision = 'b63d80a4c149'
down_revision = '64aec2e049bc'
branch_labels = None
depends_on = None


def upgrade() -> None:
    op.drop_table('mission_thread_jobs')
    with op.batch_alter_table('mission_forums') as batch:
        batch.drop_column('linked_to_thread_id')
        batch.drop_column('cleaned_for_thread_id')


def downgrade() -> None:
    with op.batch_alter_table('mission_forums') as batch:
        batch.add_column(sa.Column('linked_to_thread_id', sa.BigInteger(), nullable=True))
        batch.add_column(sa.Column('cleaned_for_thread_id', sa.BigInteger(), nullable=True))
    op.create_table(
        'mission_thread_jobs',
        sa.Column('server', sa.String(256), primary_key=True),
        sa.Column('mission_uuid', sa.Uuid(), primary_key=True),
    )
