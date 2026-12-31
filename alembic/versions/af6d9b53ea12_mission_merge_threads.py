"""Scope Discord thread mappings and persist reconciliation work."""

import sqlalchemy as sa
from alembic import op

revision = 'af6d9b53ea12'
down_revision = '153c258211ac'
branch_labels = None
depends_on = None

naming = {'uq': 'uq_%(table_name)s_%(column_0_name)s'}


def upgrade() -> None:
    old_unique = next(
        entry
        for entry in sa.inspect(op.get_bind()).get_unique_constraints('mission_forums')
        if entry['column_names'] == ['mission_uuid']
    )
    with op.batch_alter_table('mission_forums', naming_convention=naming) as batch:
        batch.drop_constraint(old_unique['name'] or 'uq_mission_forums_mission_uuid', type_='unique')
        batch.add_column(sa.Column('server', sa.String(256), nullable=True))
        batch.add_column(sa.Column('linked_to_thread_id', sa.BigInteger(), nullable=True))
        batch.add_column(sa.Column('cleaned_for_thread_id', sa.BigInteger(), nullable=True))
        batch.create_unique_constraint('uq_mission_forums_server_uuid', ['server', 'mission_uuid'])
    op.create_table(
        'mission_thread_jobs',
        sa.Column('server', sa.String(256), primary_key=True),
        sa.Column('mission_uuid', sa.Uuid(), primary_key=True),
        sa.Column('creation_started', sa.Boolean(), nullable=False, server_default=sa.false()),
    )


def downgrade() -> None:
    # Fails rather than discarding any mappings if UUIDs now overlap across servers.
    with op.batch_alter_table('mission_forums', naming_convention=naming) as batch:
        batch.drop_constraint('uq_mission_forums_server_uuid', type_='unique')
        batch.drop_column('linked_to_thread_id')
        batch.drop_column('cleaned_for_thread_id')
        batch.drop_column('server')
        batch.create_unique_constraint('uq_mission_forums_mission_uuid', ['mission_uuid'])
    op.drop_table('mission_thread_jobs')
