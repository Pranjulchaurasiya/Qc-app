"""add features to reference_assets (features of the approved sample, read once from its photo)

Revision ID: 0008
Revises: 0007
Create Date: 2026-12-03

"""
from typing import Sequence, Union

from alembic import op
import sqlalchemy as sa


revision: str = '0008'
down_revision: Union[str, Sequence[str], None] = '0007'
branch_labels: Union[str, Sequence[str], None] = None
depends_on: Union[str, Sequence[str], None] = None


def upgrade() -> None:
    with op.batch_alter_table('reference_assets', schema=None) as batch_op:
        batch_op.add_column(sa.Column('features', sa.JSON(), server_default='{}', nullable=False))


def downgrade() -> None:
    with op.batch_alter_table('reference_assets', schema=None) as batch_op:
        batch_op.drop_column('features')
