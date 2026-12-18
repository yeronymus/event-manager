"""add_source_chat_id_to_bot_outbound_logs

Revision ID: d8e9f0a1b2c3
Revises: c7d8e9f0a1b2
Create Date: 2026-12-18 15:20:00.000000

"""
from typing import Sequence, Union

from alembic import op
import sqlalchemy as sa


# revision identifiers, used by Alembic.
revision: str = "d8e9f0a1b2c3"
down_revision: Union[str, Sequence[str], None] = "c7d8e9f0a1b2"
branch_labels: Union[str, Sequence[str], None] = None
depends_on: Union[str, Sequence[str], None] = None


def upgrade() -> None:
    op.add_column(
        "bot_outbound_logs",
        sa.Column("source_chat_id", sa.BigInteger(), nullable=True),
    )
    op.create_index(
        "ix_bot_outbound_logs_source_chat_id",
        "bot_outbound_logs",
        ["source_chat_id"],
        unique=False,
    )


def downgrade() -> None:
    op.drop_index("ix_bot_outbound_logs_source_chat_id", table_name="bot_outbound_logs")
    op.drop_column("bot_outbound_logs", "source_chat_id")
