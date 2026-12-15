"""Group 2 Growth Engine: Cashback Club VIP Tiers, Subscription Renewals & Live Sales Feed Channel.

Revision ID: f2a3b4c5d6e7
Revises: e1f2a3b4c5d6
Create Date: 2026-12-15 12:05:00.000000
"""

from typing import Sequence, Union

from alembic import op
import sqlalchemy as sa


revision: str = "f2a3b4c5d6e7"
down_revision: Union[str, Sequence[str], None] = "e1f2a3b4c5d6"
branch_labels: Union[str, Sequence[str], None] = None
depends_on: Union[str, Sequence[str], None] = None


def upgrade() -> None:
    op.add_column("users", sa.Column("total_spent", sa.Numeric(12, 2), nullable=False, server_default="0.00"))
    op.add_column("users", sa.Column("total_cashback_earned", sa.Numeric(12, 2), nullable=False, server_default="0.00"))
    op.add_column("users", sa.Column("vip_tier", sa.String(length=20), nullable=False, server_default="member"))

    op.add_column("goods", sa.Column("subscription_days", sa.Integer(), nullable=False, server_default="0"))

    op.add_column("orders", sa.Column("cashback_awarded", sa.Numeric(12, 2), nullable=False, server_default="0.00"))
    op.add_column("orders", sa.Column("cashback_processed", sa.Boolean(), nullable=False, server_default=sa.text("false")))
    op.add_column("orders", sa.Column("expires_at", sa.DateTime(timezone=True), nullable=True))
    op.add_column("orders", sa.Column("renewal_reminder_sent_at", sa.DateTime(timezone=True), nullable=True))
    op.create_index("ix_orders_expires_at", "orders", ["expires_at"])

    op.create_table(
        "growth_settings",
        sa.Column("id", sa.Integer(), primary_key=True),
        sa.Column("loyalty_enabled", sa.Boolean(), nullable=False, server_default=sa.text("true")),
        sa.Column("tier_member_percent", sa.Numeric(5, 2), nullable=False, server_default="0.50"),
        sa.Column("tier_pro_threshold", sa.Numeric(10, 2), nullable=False, server_default="50.00"),
        sa.Column("tier_pro_percent", sa.Numeric(5, 2), nullable=False, server_default="1.50"),
        sa.Column("tier_elite_threshold", sa.Numeric(10, 2), nullable=False, server_default="150.00"),
        sa.Column("tier_elite_percent", sa.Numeric(5, 2), nullable=False, server_default="2.50"),
        sa.Column("tier_king_threshold", sa.Numeric(10, 2), nullable=False, server_default="400.00"),
        sa.Column("tier_king_percent", sa.Numeric(5, 2), nullable=False, server_default="4.00"),
        sa.Column("tier_king_bonus", sa.Numeric(10, 2), nullable=False, server_default="2.00"),
        sa.Column("renewal_reminders_enabled", sa.Boolean(), nullable=False, server_default=sa.text("true")),
        sa.Column("renewal_days_before", sa.Integer(), nullable=False, server_default="3"),
        sa.Column("sales_feed_enabled", sa.Boolean(), nullable=False, server_default=sa.text("false")),
        sa.Column("sales_feed_channel", sa.String(length=128), nullable=True),
        sa.Column("sales_feed_channel_url", sa.String(length=255), nullable=True),
        sa.Column("mandatory_channel_sub", sa.Boolean(), nullable=False, server_default=sa.text("false")),
        sa.Column("updated_at", sa.DateTime(timezone=True), nullable=False, server_default=sa.func.now()),
    )


def downgrade() -> None:
    op.drop_table("growth_settings")
    op.drop_index("ix_orders_expires_at", table_name="orders")
    op.drop_column("orders", "renewal_reminder_sent_at")
    op.drop_column("orders", "expires_at")
    op.drop_column("orders", "cashback_processed")
    op.drop_column("orders", "cashback_awarded")
    op.drop_column("goods", "subscription_days")
    op.drop_column("users", "vip_tier")
    op.drop_column("users", "total_cashback_earned")
    op.drop_column("users", "total_spent")
