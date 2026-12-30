"""Add pending_order_expire_minutes to web_store_settings for auto-cancelling unconfirmed web orders.

Revision ID: x0m1n2o3p4q6
Revises: w9l0m1n2o3p5
Create Date: 2026-12-30 13:25:00.000000
"""

from typing import Sequence, Union

from alembic import op
import sqlalchemy as sa


revision: str = "x0m1n2o3p4q6"
down_revision: Union[str, None] = "w9l0m1n2o3p5"
branch_labels: Union[str, Sequence[str], None] = None
depends_on: Union[str, Sequence[str], None] = None


def _has_column(insp, table: str, col: str) -> bool:
    if not insp.has_table(table):
        return False
    return any(c["name"] == col for c in insp.get_columns(table))


def upgrade() -> None:
    bind = op.get_bind()
    insp = sa.inspect(bind)
    if insp.has_table("web_store_settings") and not _has_column(insp, "web_store_settings", "pending_order_expire_minutes"):
        op.add_column(
            "web_store_settings",
            sa.Column("pending_order_expire_minutes", sa.Integer(), nullable=False, server_default="60"),
        )


def downgrade() -> None:
    bind = op.get_bind()
    insp = sa.inspect(bind)
    if _has_column(insp, "web_store_settings", "pending_order_expire_minutes"):
        op.drop_column("web_store_settings", "pending_order_expire_minutes")
