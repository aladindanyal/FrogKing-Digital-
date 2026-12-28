"""Add custom_warranty on web_product_configs and ai_summary on web_chat_sessions.

Revision ID: v8k9l0m1n2o4
Revises: u7j8k9l0m1n3
Create Date: 2026-12-28 23:20:00.000000
"""

from typing import Sequence, Union

from alembic import op
import sqlalchemy as sa


revision: str = "v8k9l0m1n2o4"
down_revision: Union[str, None] = "u7j8k9l0m1n3"
branch_labels: Union[str, Sequence[str], None] = None
depends_on: Union[str, Sequence[str], None] = None


def _has_column(insp, table: str, col: str) -> bool:
    if not insp.has_table(table):
        return False
    return any(c["name"] == col for c in insp.get_columns(table))


def upgrade() -> None:
    bind = op.get_bind()
    insp = sa.inspect(bind)

    if insp.has_table("web_product_configs") and not _has_column(insp, "web_product_configs", "custom_warranty"):
        op.add_column(
            "web_product_configs",
            sa.Column("custom_warranty", sa.String(length=120), nullable=True),
        )

    if insp.has_table("web_chat_sessions") and not _has_column(insp, "web_chat_sessions", "ai_summary"):
        op.add_column(
            "web_chat_sessions",
            sa.Column("ai_summary", sa.Text(), nullable=True),
        )


def downgrade() -> None:
    bind = op.get_bind()
    insp = sa.inspect(bind)

    if _has_column(insp, "web_chat_sessions", "ai_summary"):
        op.drop_column("web_chat_sessions", "ai_summary")

    if _has_column(insp, "web_product_configs", "custom_warranty"):
        op.drop_column("web_product_configs", "custom_warranty")
