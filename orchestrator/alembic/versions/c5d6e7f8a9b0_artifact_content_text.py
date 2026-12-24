"""artifact.content_text: a result as it was written, with its sections in order

Revision ID: c5d6e7f8a9b0
Revises: b4c5d6e7f8a9
Create Date: 2026-12-24

"""
from typing import Sequence, Union

import sqlalchemy as sa
from alembic import op


revision: str = 'c5d6e7f8a9b0'
down_revision: Union[str, None] = 'b4c5d6e7f8a9'
branch_labels: Union[str, Sequence[str], None] = None
depends_on: Union[str, Sequence[str], None] = None


def upgrade() -> None:
    op.add_column('artifact', sa.Column('content_text', sa.Text(), nullable=True))


def downgrade() -> None:
    op.drop_column('artifact', 'content_text')
