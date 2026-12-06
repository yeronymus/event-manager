"""add_bot_outbound_logs

Revision ID: c7d8e9f0a1b2
Revises: a2b3c4d5e6f7
Create Date: 2026-12-06 20:10:00.000000

"""
from typing import Sequence, Union

from alembic import op
import sqlalchemy as sa


# revision identifiers, used by Alembic.
revision: str = "c7d8e9f0a1b2"
down_revision: Union[str, Sequence[str], None] = "a2b3c4d5e6f7"
branch_labels: Union[str, Sequence[str], None] = None
depends_on: Union[str, Sequence[str], None] = None


def upgrade() -> None:
    op.create_table(
        "bot_outbound_logs",
        sa.Column("id", sa.Integer(), nullable=False),
        sa.Column("target_chat_id", sa.BigInteger(), nullable=False),
        sa.Column("direction", sa.String(length=16), nullable=False),
        sa.Column("method", sa.String(length=48), nullable=False),
        sa.Column("content_type", sa.String(length=24), nullable=False),
        sa.Column("file_name", sa.String(length=255), nullable=True),
        sa.Column("text_preview", sa.Text(), nullable=True),
        sa.Column("status", sa.String(length=16), nullable=False),
        sa.Column("error_detail", sa.Text(), nullable=True),
        sa.Column("telegram_message_id", sa.BigInteger(), nullable=True),
        sa.Column("request_id", sa.String(length=64), nullable=True),
        sa.Column("duration_ms", sa.Integer(), nullable=True),
        sa.Column(
            "created_at",
            sa.DateTime(timezone=True),
            server_default=sa.text("now()"),
            nullable=False,
        ),
        sa.PrimaryKeyConstraint("id"),
    )
    op.create_index("ix_bot_outbound_logs_id", "bot_outbound_logs", ["id"], unique=False)
    op.create_index(
        "ix_bot_outbound_logs_target_chat_id",
        "bot_outbound_logs",
        ["target_chat_id"],
        unique=False,
    )
    op.create_index("ix_bot_outbound_logs_direction", "bot_outbound_logs", ["direction"], unique=False)
    op.create_index("ix_bot_outbound_logs_method", "bot_outbound_logs", ["method"], unique=False)
    op.create_index("ix_bot_outbound_logs_status", "bot_outbound_logs", ["status"], unique=False)
    op.create_index("ix_bot_outbound_logs_request_id", "bot_outbound_logs", ["request_id"], unique=False)
    op.create_index("ix_bot_outbound_logs_created_at", "bot_outbound_logs", ["created_at"], unique=False)


def downgrade() -> None:
    op.drop_index("ix_bot_outbound_logs_created_at", table_name="bot_outbound_logs")
    op.drop_index("ix_bot_outbound_logs_request_id", table_name="bot_outbound_logs")
    op.drop_index("ix_bot_outbound_logs_status", table_name="bot_outbound_logs")
    op.drop_index("ix_bot_outbound_logs_method", table_name="bot_outbound_logs")
    op.drop_index("ix_bot_outbound_logs_direction", table_name="bot_outbound_logs")
    op.drop_index("ix_bot_outbound_logs_target_chat_id", table_name="bot_outbound_logs")
    op.drop_index("ix_bot_outbound_logs_id", table_name="bot_outbound_logs")
    op.drop_table("bot_outbound_logs")
