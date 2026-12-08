"""add database-backed Telegram administrators

Revision ID: e5a3c7d9f1b2
Revises: d4f2b8c6e1a0
"""
from typing import Sequence, Union
from alembic import op
import sqlalchemy as sa

revision: str = "e5a3c7d9f1b2"
down_revision: Union[str, None] = "d4f2b8c6e1a0"
branch_labels: Union[str, Sequence[str], None] = None
depends_on: Union[str, Sequence[str], None] = None


def upgrade() -> None:
    op.create_table(
        "telegram_admins",
        sa.Column("chat_id", sa.Integer(), primary_key=True),
        sa.Column("label", sa.String(length=160), nullable=False, server_default=""),
        sa.Column("role", sa.String(length=30), nullable=False, server_default="admin"),
        sa.Column("is_active", sa.Boolean(), nullable=False, server_default=sa.true()),
        sa.Column("created_at", sa.DateTime(timezone=True), server_default=sa.text("(CURRENT_TIMESTAMP)"), nullable=False),
        sa.Column("updated_at", sa.DateTime(timezone=True), server_default=sa.text("(CURRENT_TIMESTAMP)"), nullable=False),
    )


def downgrade() -> None:
    op.drop_table("telegram_admins")
