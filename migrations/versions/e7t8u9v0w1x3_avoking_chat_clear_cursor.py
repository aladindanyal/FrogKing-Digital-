"""Add customer_cleared_before_id cursor on WebChatSession so New Chat resets persist cleanly while Admin Inbox keeps full history.

Revision ID: e7t8u9v0w1x3
Revises: d6s7t8u9v0w2
Create Date: 2027-01-02 08:05:00.000000
"""

from typing import Sequence, Union

from alembic import op
import sqlalchemy as sa


revision: str = "e7t8u9v0w1x3"
down_revision: Union[str, None] = "d6s7t8u9v0w2"
branch_labels: Union[str, Sequence[str], None] = None
depends_on: Union[str, Sequence[str], None] = None


def _has_column(insp, table: str, col: str) -> bool:
    if not insp.has_table(table):
        return False
    return any(c["name"] == col for c in insp.get_columns(table))


def upgrade() -> None:
    bind = op.get_bind()
    insp = sa.inspect(bind)
    if insp.has_table("web_chat_sessions") and not _has_column(insp, "web_chat_sessions", "customer_cleared_before_id"):
        op.add_column(
            "web_chat_sessions",
            sa.Column("customer_cleared_before_id", sa.Integer(), nullable=False, server_default="0"),
        )


def downgrade() -> None:
    bind = op.get_bind()
    insp = sa.inspect(bind)
    if insp.has_table("web_chat_sessions") and _has_column(insp, "web_chat_sessions", "customer_cleared_before_id"):
        op.drop_column("web_chat_sessions", "customer_cleared_before_id")
