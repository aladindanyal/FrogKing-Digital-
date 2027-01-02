"""Add web_notifications table (In-App Offers & Alerts Center) and Post-Purchase Smart Follow-Up settings on WebStoreSettings / WebOrder.

Revision ID: f8u9v0w1x2y4
Revises: e7t8u9v0w1x3
Create Date: 2027-01-02 15:00:00.000000
"""

from typing import Sequence, Union

from alembic import op
import sqlalchemy as sa


revision: str = "f8u9v0w1x2y4"
down_revision: Union[str, None] = "e7t8u9v0w1x3"
branch_labels: Union[str, Sequence[str], None] = None
depends_on: Union[str, Sequence[str], None] = None


def _has_column(insp, table: str, col: str) -> bool:
    if not insp.has_table(table):
        return False
    return any(c["name"] == col for c in insp.get_columns(table))


def upgrade() -> None:
    bind = op.get_bind()
    insp = sa.inspect(bind)

    if not insp.has_table("web_notifications"):
        op.create_table(
            "web_notifications",
            sa.Column("id", sa.Integer(), primary_key=True),
            sa.Column("title", sa.String(160), nullable=False),
            sa.Column("body", sa.Text(), nullable=False),
            sa.Column("badge_text", sa.String(64), nullable=True),
            sa.Column("click_url", sa.String(300), nullable=True),
            sa.Column("style", sa.String(24), nullable=False, server_default="promo"),
            sa.Column("target_scope", sa.String(24), nullable=False, server_default="all"),
            sa.Column("target_segment", sa.String(32), nullable=True),
            sa.Column("target_visitor_ids", sa.JSON(), nullable=True),
            sa.Column("is_active", sa.Boolean(), nullable=False, server_default=sa.text("true")),
            sa.Column("expires_at", sa.DateTime(timezone=True), nullable=True),
            sa.Column("created_at", sa.DateTime(timezone=True), nullable=False, server_default=sa.func.now()),
        )
        op.create_index("ix_web_notifications_target_scope", "web_notifications", ["target_scope"])
        op.create_index("ix_web_notifications_is_active", "web_notifications", ["is_active"])
        op.create_index("ix_web_notifications_expires_at", "web_notifications", ["expires_at"])
        op.create_index("ix_web_notifications_created_at", "web_notifications", ["created_at"])

    if insp.has_table("web_store_settings"):
        new_cols = [
            ("post_followup_enabled", sa.Column("post_followup_enabled", sa.Boolean(), nullable=False, server_default=sa.text("false"))),
            ("post_followup_delay_hours", sa.Column("post_followup_delay_hours", sa.Integer(), nullable=False, server_default=sa.text("24"))),
            ("post_followup_mode", sa.Column("post_followup_mode", sa.String(24), nullable=False, server_default="none")),
            ("post_followup_reward_type", sa.Column("post_followup_reward_type", sa.String(16), nullable=False, server_default="percent")),
            ("post_followup_reward_value", sa.Column("post_followup_reward_value", sa.Numeric(10, 2), nullable=False, server_default="10.00")),
            ("post_followup_coupon_days", sa.Column("post_followup_coupon_days", sa.Integer(), nullable=False, server_default=sa.text("7"))),
            ("post_followup_message", sa.Column("post_followup_message", sa.Text(), nullable=True)),
        ]
        for cname, col in new_cols:
            if not _has_column(insp, "web_store_settings", cname):
                op.add_column("web_store_settings", col)

    if insp.has_table("web_orders") and not _has_column(insp, "web_orders", "post_purchase_followup_sent_at"):
        op.add_column(
            "web_orders",
            sa.Column("post_purchase_followup_sent_at", sa.DateTime(timezone=True), nullable=True),
        )
        op.create_index("ix_web_orders_post_purchase_followup_sent_at", "web_orders", ["post_purchase_followup_sent_at"])


def downgrade() -> None:
    bind = op.get_bind()
    insp = sa.inspect(bind)
    if insp.has_table("web_orders") and _has_column(insp, "web_orders", "post_purchase_followup_sent_at"):
        op.drop_index("ix_web_orders_post_purchase_followup_sent_at", table_name="web_orders")
        op.drop_column("web_orders", "post_purchase_followup_sent_at")
    if insp.has_table("web_store_settings"):
        for cname in (
            "post_followup_message",
            "post_followup_coupon_days",
            "post_followup_reward_value",
            "post_followup_reward_type",
            "post_followup_mode",
            "post_followup_delay_hours",
            "post_followup_enabled",
        ):
            if _has_column(insp, "web_store_settings", cname):
                op.drop_column("web_store_settings", cname)
    if insp.has_table("web_notifications"):
        op.drop_table("web_notifications")
