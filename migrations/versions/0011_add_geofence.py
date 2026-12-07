"""add geofence: inspections.vendor_geo (latest phone location) and vendor_sites (factory point per vendor)

Revision ID: 0011
Revises: 0010
Create Date: 2026-12-07

"""
from typing import Sequence, Union

from alembic import op
import sqlalchemy as sa


revision: str = '0011'
down_revision: Union[str, Sequence[str], None] = '0010'
branch_labels: Union[str, Sequence[str], None] = None
depends_on: Union[str, Sequence[str], None] = None


def upgrade() -> None:
    op.create_table(
        'vendor_sites',
        sa.Column('vendor_code', sa.String(length=32), nullable=False),
        sa.Column('lat', sa.Float(), nullable=False),
        sa.Column('lng', sa.Float(), nullable=False),
        sa.Column('radius_m', sa.Float(), nullable=False),
        sa.Column('source', sa.String(length=32), nullable=False, server_default=''),
        sa.Column('set_by_id', sa.Integer(), nullable=True),
        sa.Column('from_inspection_id', sa.Integer(), nullable=True),
        sa.Column('set_at', sa.DateTime(timezone=True), nullable=True),
        sa.ForeignKeyConstraint(['set_by_id'], ['users.id']),
        sa.PrimaryKeyConstraint('vendor_code'),
    )
    with op.batch_alter_table('inspections', schema=None) as batch_op:
        batch_op.add_column(sa.Column('vendor_geo', sa.JSON(), server_default='{}', nullable=False))


def downgrade() -> None:
    with op.batch_alter_table('inspections', schema=None) as batch_op:
        batch_op.drop_column('vendor_geo')
    op.drop_table('vendor_sites')
