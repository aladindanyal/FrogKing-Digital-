"""Add channel membership tracking on users and Flash Sale attribution columns on orders.

Revision ID: q3f4g5h6i7j9
Revises: p2e3f4g5h6i8
Create Date: 2026-12-27 10:15:00.000000
"""

from typing import Sequence, Union

from alembic import op
import sqlalchemy as sa


revision: str = "q3f4g5h6i7j9"
down_revision: Union[str, None] = "p2e3f4g5h6i8"
branch_labels: Union[str, Sequence[str], None] = None
depends_on: Union[str, Sequence[str], None] = None


def _has_column(insp, table_name: str, col_name: str) -> bool:
    return any(c["name"] == col_name for c in insp.get_columns(table_name))


def _has_index(insp, table_name: str, idx_name: str) -> bool:
    return any(ix["name"] == idx_name for ix in insp.get_indexes(table_name))


def upgrade() -> None:
    bind = op.get_bind()
    insp = sa.inspect(bind)

    if insp.has_table("users"):
        if not _has_column(insp, "users", "is_channel_member"):
            op.add_column("users", sa.Column("is_channel_member", sa.Boolean(), nullable=True))
        if not _has_column(insp, "users", "channel_checked_at"):
            op.add_column("users", sa.Column("channel_checked_at", sa.DateTime(timezone=True), nullable=True))
        if not _has_index(insp, "users", "ix_users_is_channel_member"):
            op.create_index("ix_users_is_channel_member", "users", ["is_channel_member"], unique=False)

    if insp.has_table("orders"):
        if not _has_column(insp, "orders", "sale_campaign_id"):
            op.add_column("orders", sa.Column("sale_campaign_id", sa.Integer(), nullable=True))
        if not _has_column(insp, "orders", "sale_discount_total"):
            op.add_column(
                "orders",
                sa.Column("sale_discount_total", sa.Numeric(12, 2), nullable=False, server_default=sa.text("0.00")),
            )
        if not _has_index(insp, "orders", "ix_orders_sale_campaign_id"):
            op.create_index("ix_orders_sale_campaign_id", "orders", ["sale_campaign_id"], unique=False)


def downgrade() -> None:
    bind = op.get_bind()
    insp = sa.inspect(bind)

    if insp.has_table("orders"):
        if _has_index(insp, "orders", "ix_orders_sale_campaign_id"):
            op.drop_index("ix_orders_sale_campaign_id", table_name="orders")
        if _has_column(insp, "orders", "sale_discount_total"):
            op.drop_column("orders", "sale_discount_total")
        if _has_column(insp, "orders", "sale_campaign_id"):
            op.drop_column("orders", "sale_campaign_id")

    if insp.has_table("users"):
        if _has_index(insp, "users", "ix_users_is_channel_member"):
            op.drop_index("ix_users_is_channel_member", table_name="users")
        if _has_column(insp, "users", "channel_checked_at"):
            op.drop_column("users", "channel_checked_at")
        if _has_column(insp, "users", "is_channel_member"):
            op.drop_column("users", "is_channel_member")
