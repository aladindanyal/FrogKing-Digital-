"""Add AvoKing Phase 3 Growth schema: Verified Reviews, Cashback Club, Referrals & Auto-Renewal Push.

Revision ID: y1n2o3p4q5r7
Revises: x0m1n2o3p4q6
Create Date: 2026-12-30 16:20:00.000000
"""

from typing import Sequence, Union

from alembic import op
import sqlalchemy as sa


revision: str = "y1n2o3p4q5r7"
down_revision: Union[str, None] = "x0m1n2o3p4q6"
branch_labels: Union[str, Sequence[str], None] = None
depends_on: Union[str, Sequence[str], None] = None


def _has_column(insp, table: str, col: str) -> bool:
    if not insp.has_table(table):
        return False
    return any(c["name"] == col for c in insp.get_columns(table))


def _has_index(insp, table: str, idx: str) -> bool:
    if not insp.has_table(table):
        return False
    return any(ix.get("name") == idx for ix in insp.get_indexes(table))


def upgrade() -> None:
    bind = op.get_bind()
    insp = sa.inspect(bind)

    # 1. WebStoreSettings growth controls
    if insp.has_table("web_store_settings"):
        settings_cols = [
            ("reviews_enabled", sa.Column("reviews_enabled", sa.Boolean(), nullable=False, server_default=sa.text("true"))),
            ("trust_ticker_enabled", sa.Column("trust_ticker_enabled", sa.Boolean(), nullable=False, server_default=sa.text("true"))),
            ("cashback_enabled", sa.Column("cashback_enabled", sa.Boolean(), nullable=False, server_default=sa.text("true"))),
            ("cashback_percent", sa.Column("cashback_percent", sa.Numeric(5, 2), nullable=False, server_default="5.00")),
            ("referral_enabled", sa.Column("referral_enabled", sa.Boolean(), nullable=False, server_default=sa.text("true"))),
            ("referral_referrer_reward_jod", sa.Column("referral_referrer_reward_jod", sa.Numeric(10, 2), nullable=False, server_default="0.50")),
            ("referral_friend_discount_percent", sa.Column("referral_friend_discount_percent", sa.Numeric(5, 2), nullable=False, server_default="5.00")),
            ("renewal_reminders_enabled", sa.Column("renewal_reminders_enabled", sa.Boolean(), nullable=False, server_default=sa.text("true"))),
            ("renewal_remind_days_before", sa.Column("renewal_remind_days_before", sa.Integer(), nullable=False, server_default="3")),
        ]
        for cname, col in settings_cols:
            if not _has_column(insp, "web_store_settings", cname):
                op.add_column("web_store_settings", col)

    # 2. WebVisitor cashback wallet & referral attribution
    if insp.has_table("web_visitors"):
        if not _has_column(insp, "web_visitors", "cashback_balance_jod"):
            op.add_column("web_visitors", sa.Column("cashback_balance_jod", sa.Numeric(12, 2), nullable=False, server_default="0.00"))
        if not _has_column(insp, "web_visitors", "referred_by_visitor_id"):
            op.add_column(
                "web_visitors",
                sa.Column("referred_by_visitor_id", sa.Integer(), sa.ForeignKey("web_visitors.id", ondelete="SET NULL"), nullable=True),
            )
        if not _has_index(insp, "web_visitors", "ix_web_visitors_referred_by_visitor_id"):
            op.create_index("ix_web_visitors_referred_by_visitor_id", "web_visitors", ["referred_by_visitor_id"])
        if not _has_column(insp, "web_visitors", "referral_rewarded"):
            op.add_column("web_visitors", sa.Column("referral_rewarded", sa.Boolean(), nullable=False, server_default=sa.text("false")))

    # 3. WebOrder cashback, referral discount & subscription expiry tracking
    if insp.has_table("web_orders"):
        order_cols = [
            ("cashback_used_jod", sa.Column("cashback_used_jod", sa.Numeric(12, 2), nullable=False, server_default="0.00")),
            ("cashback_earned_jod", sa.Column("cashback_earned_jod", sa.Numeric(12, 2), nullable=False, server_default="0.00")),
            ("referral_discount_jod", sa.Column("referral_discount_jod", sa.Numeric(12, 2), nullable=False, server_default="0.00")),
            ("subscription_days", sa.Column("subscription_days", sa.Integer(), nullable=True)),
            ("expires_at", sa.Column("expires_at", sa.DateTime(timezone=True), nullable=True)),
            ("renewal_notified_at", sa.Column("renewal_notified_at", sa.DateTime(timezone=True), nullable=True)),
        ]
        for cname, col in order_cols:
            if not _has_column(insp, "web_orders", cname):
                op.add_column("web_orders", col)
        if not _has_index(insp, "web_orders", "ix_web_orders_expires_at"):
            op.create_index("ix_web_orders_expires_at", "web_orders", ["expires_at"])

    # 4. WebReview table for verified buyer ratings & social proof
    if not insp.has_table("web_reviews"):
        op.create_table(
            "web_reviews",
            sa.Column("id", sa.Integer(), primary_key=True),
            sa.Column("order_id", sa.Integer(), sa.ForeignKey("web_orders.id", ondelete="SET NULL"), nullable=True, index=True),
            sa.Column("visitor_id", sa.Integer(), sa.ForeignKey("web_visitors.id", ondelete="SET NULL"), nullable=True, index=True),
            sa.Column("goods_id", sa.Integer(), sa.ForeignKey("goods.id", ondelete="SET NULL"), nullable=True, index=True),
            sa.Column("customer_name", sa.String(length=80), nullable=False),
            sa.Column("customer_city", sa.String(length=48), nullable=True),
            sa.Column("product_name", sa.String(length=160), nullable=False),
            sa.Column("rating", sa.Integer(), nullable=False, server_default="5"),
            sa.Column("comment", sa.String(length=500), nullable=True),
            sa.Column("is_verified_buyer", sa.Boolean(), nullable=False, server_default=sa.text("true")),
            sa.Column("is_approved", sa.Boolean(), nullable=False, server_default=sa.text("false"), index=True),
            sa.Column("created_at", sa.DateTime(timezone=True), nullable=False, server_default=sa.func.now(), index=True),
            sa.CheckConstraint("rating >= 1 AND rating <= 5", name="ck_wr_rating"),
        )


def downgrade() -> None:
    bind = op.get_bind()
    insp = sa.inspect(bind)
    if insp.has_table("web_reviews"):
        op.drop_table("web_reviews")
    for cname in ("renewal_notified_at", "expires_at", "subscription_days", "referral_discount_jod", "cashback_earned_jod", "cashback_used_jod"):
        if _has_column(insp, "web_orders", cname):
            op.drop_column("web_orders", cname)
    for cname in ("referral_rewarded", "referred_by_visitor_id", "cashback_balance_jod"):
        if _has_column(insp, "web_visitors", cname):
            op.drop_column("web_visitors", cname)
    for cname in (
        "renewal_remind_days_before", "renewal_reminders_enabled",
        "referral_friend_discount_percent", "referral_referrer_reward_jod", "referral_enabled",
        "cashback_percent", "cashback_enabled", "trust_ticker_enabled", "reviews_enabled",
    ):
        if _has_column(insp, "web_store_settings", cname):
            op.drop_column("web_store_settings", cname)
