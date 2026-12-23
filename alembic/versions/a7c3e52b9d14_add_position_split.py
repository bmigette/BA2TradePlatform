"""position_split: the state of a stock split for an account's expert positions

Revision ID: a7c3e52b9d14
Revises: b61e0d7f4a92
Create Date: 2026-12-22

A NEW table: ``create_all`` at startup builds it too. IDEMPOTENT, like b61e0d7f4a92.
"""
from typing import Sequence, Union

from alembic import op
import sqlalchemy as sa


revision: str = 'a7c3e52b9d14'
down_revision: Union[str, Sequence[str], None] = 'b61e0d7f4a92'
branch_labels: Union[str, Sequence[str], None] = None
depends_on: Union[str, Sequence[str], None] = None


def upgrade() -> None:
    if not sa.inspect(op.get_bind()).has_table('position_split'):
        op.create_table(
            'position_split',
            sa.Column('id', sa.Integer(), nullable=False),
            sa.Column('account_id', sa.Integer(), sa.ForeignKey('accountdefinition.id', ondelete='CASCADE'), nullable=False),
            sa.Column('symbol', sa.String(), nullable=False),
            sa.Column('split_day', sa.String(), nullable=False),
            sa.Column('ratio', sa.Float(), nullable=True),
            sa.Column('state', sa.String(), nullable=False),
            sa.Column('shares_before', sa.Float(), nullable=True),
            sa.Column('avg_before', sa.Float(), nullable=True),
            sa.Column('price_before', sa.Float(), nullable=True),
            sa.Column('split_shown', sa.Boolean(), nullable=False),
            sa.Column('fills_before', sa.JSON(), nullable=True),
            sa.Column('attempts', sa.Integer(), nullable=False),
            sa.Column('note', sa.String(), nullable=True),
            sa.Column('created_at', sa.DateTime(), nullable=False),
            sa.Column('updated_at', sa.DateTime(), nullable=False),
            sa.PrimaryKeyConstraint('id'),
            sa.UniqueConstraint('account_id', 'symbol', 'split_day', name='uq_position_split'),
        )
        op.create_index('ix_position_split_account_id', 'position_split', ['account_id'])


def downgrade() -> None:
    if sa.inspect(op.get_bind()).has_table('position_split'):
        op.drop_table('position_split')
