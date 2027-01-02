"""Remove state used to scan Discord for interrupted thread creations."""

import sqlalchemy as sa
from alembic import op

revision = '64aec2e049bc'
down_revision = 'af6d9b53ea12'
branch_labels = None
depends_on = None


def upgrade() -> None:
    with op.batch_alter_table('mission_thread_jobs') as batch:
        batch.drop_column('creation_started')


def downgrade() -> None:
    with op.batch_alter_table('mission_thread_jobs') as batch:
        batch.add_column(sa.Column('creation_started', sa.Boolean(), nullable=False, server_default=sa.false()))
