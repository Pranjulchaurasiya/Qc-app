"""add discarded_at / by / reason to evidence (QC reset of a check keeps the old captures for audit)

Revision ID: 0007
Revises: 0006
Create Date: 2026-12-03

"""
from typing import Sequence, Union

from alembic import op
import sqlalchemy as sa


revision: str = '0007'
down_revision: Union[str, Sequence[str], None] = '0006'
branch_labels: Union[str, Sequence[str], None] = None
depends_on: Union[str, Sequence[str], None] = None


def upgrade() -> None:
    with op.batch_alter_table('evidence', schema=None) as batch_op:
        batch_op.add_column(sa.Column('discarded_at', sa.DateTime(timezone=True), nullable=True))
        batch_op.add_column(sa.Column('discarded_by_id', sa.Integer(), nullable=True))
        batch_op.add_column(sa.Column('discard_reason', sa.Text(), server_default='', nullable=False))
        batch_op.create_index(batch_op.f('ix_evidence_discarded_at'), ['discarded_at'], unique=False)
        batch_op.create_foreign_key(batch_op.f('fk_evidence_discarded_by_id_users'), 'users', ['discarded_by_id'], ['id'])


def downgrade() -> None:
    with op.batch_alter_table('evidence', schema=None) as batch_op:
        batch_op.drop_constraint(batch_op.f('fk_evidence_discarded_by_id_users'), type_='foreignkey')
        batch_op.drop_index(batch_op.f('ix_evidence_discarded_at'))
        batch_op.drop_column('discard_reason')
        batch_op.drop_column('discarded_by_id')
        batch_op.drop_column('discarded_at')
