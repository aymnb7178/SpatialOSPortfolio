"""add site settings for controlled maintenance mode

Revision ID: d4f2b8c6e1a0
Revises: c1e7a9f4b2d0
"""
from typing import Sequence, Union
from alembic import op
import sqlalchemy as sa

revision: str = "d4f2b8c6e1a0"
down_revision: Union[str, None] = "c1e7a9f4b2d0"
branch_labels: Union[str, Sequence[str], None] = None
depends_on: Union[str, Sequence[str], None] = None


def upgrade() -> None:
    op.create_table(
        "site_settings",
        sa.Column("key", sa.String(length=80), primary_key=True),
        sa.Column("value", sa.String(length=2000), nullable=False, server_default=""),
        sa.Column("updated_at", sa.DateTime(timezone=True), server_default=sa.text("(CURRENT_TIMESTAMP)"), nullable=False),
    )
    op.bulk_insert(sa.table("site_settings", sa.column("key", sa.String), sa.column("value", sa.String)), [
        {"key": "maintenance_mode", "value": "false"},
    ])


def downgrade() -> None:
    op.drop_table("site_settings")
