"""allocator_protection_basis: when a protection's stored prices were last valid (stock splits)

Revision ID: b61e0d7f4a92
Revises: f4c2a8d61b39
Create Date: 2026-12-22

A NEW table, not columns on ``allocator_protection``: ``create_all`` at startup builds it, so the app never runs
against a table that misses a column it selects. Absence of a row == the basis of the newest placed order.
IDEMPOTENT, like d5a1f93e2c70.
"""
from typing import Sequence, Union

from alembic import op
import sqlalchemy as sa


revision: str = 'b61e0d7f4a92'
down_revision: Union[str, Sequence[str], None] = 'f4c2a8d61b39'
branch_labels: Union[str, Sequence[str], None] = None
depends_on: Union[str, Sequence[str], None] = None


def upgrade() -> None:
    if not sa.inspect(op.get_bind()).has_table('allocator_protection_basis'):
        op.create_table(
            'allocator_protection_basis',
            sa.Column('protection_id', sa.Integer(),
                      sa.ForeignKey('allocator_protection.id', ondelete='CASCADE'), nullable=False),
            sa.Column('basis_at', sa.DateTime(), nullable=False),
            sa.Column('split_at', sa.DateTime(), nullable=True),
            sa.Column('note', sa.String(), nullable=True),
            sa.Column('watch_day', sa.String(), nullable=True),
            sa.Column('watch_price', sa.Float(), nullable=True),
            sa.Column('ignored_day', sa.String(), nullable=True),
            sa.PrimaryKeyConstraint('protection_id'),
        )


def downgrade() -> None:
    if sa.inspect(op.get_bind()).has_table('allocator_protection_basis'):
        op.drop_table('allocator_protection_basis')
