"""agents on the old default model move to the new one

The agent form never offered claude-sonnet-5, so an agent that has it got it as the default. A model somebody picked is
left alone, and so is `session_agent.model`: that is the record of what a past session ran on.

Revision ID: a3b4c5d6e7f8
Revises: f2a3b4c5d6e7
Create Date: 2026-12-24

"""
from typing import Sequence, Union

from alembic import op


revision: str = 'a3b4c5d6e7f8'
down_revision: Union[str, None] = 'f2a3b4c5d6e7'
branch_labels: Union[str, Sequence[str], None] = None
depends_on: Union[str, Sequence[str], None] = None


def upgrade() -> None:
    op.execute("UPDATE agent SET model = 'claude-sonnet-5-5' WHERE model = 'claude-sonnet-5'")


def downgrade() -> None:
    pass  # which agents were moved is not recorded, and the old code runs either model
