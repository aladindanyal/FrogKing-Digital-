"""Add AvoKing Web Store tables (settings, category/product overrides, visitors, campaigns, abandoned intents, orders, restock alerts).

Revision ID: r4g5h6i7j8k0
Revises: q3f4g5h6i7j9
Create Date: 2026-12-27 22:15:00.000000
"""

from typing import Sequence, Union

from alembic import op
import sqlalchemy as sa
from sqlalchemy.dialects import postgresql


revision: str = "r4g5h6i7j8k0"
down_revision: Union[str, None] = "q3f4g5h6i7j9"
branch_labels: Union[str, Sequence[str], None] = None
depends_on: Union[str, Sequence[str], None] = None


def _json_type():
    return sa.JSON().with_variant(postgresql.JSONB(astext_type=sa.Text()), "postgresql")


def upgrade() -> None:
    bind = op.get_bind()
    insp = sa.inspect(bind)

    if not insp.has_table("web_store_settings"):
        op.create_table(
            "web_store_settings",
            sa.Column("id", sa.Integer(), primary_key=True),
            sa.Column("store_name", sa.String(length=80), nullable=False, server_default="AvoKing"),
            sa.Column("tagline", sa.String(length=160), nullable=False, server_default="الأردن · تسليم رقمي فوري"),
            sa.Column("domain", sa.String(length=120), nullable=False, server_default="avoking.shop"),
            sa.Column("is_live", sa.Boolean(), nullable=False, server_default=sa.text("true")),
            sa.Column("whatsapp_number", sa.String(length=32), nullable=False, server_default="962781665534"),
            sa.Column("currency_code", sa.String(length=12), nullable=False, server_default="JOD"),
            sa.Column("currency_symbol", sa.String(length=16), nullable=False, server_default="د.أ"),
            sa.Column("exchange_rate", sa.Numeric(10, 4), nullable=False, server_default="0.7200"),
            sa.Column("pricing_base", sa.String(length=20), nullable=False, server_default="telegram_price"),
            sa.Column("default_markup_percent", sa.Numeric(6, 2), nullable=False, server_default="0.00"),
            sa.Column("default_fixed_markup_jod", sa.Numeric(10, 2), nullable=False, server_default="0.00"),
            sa.Column("rounding_step", sa.Numeric(6, 2), nullable=False, server_default="0.05"),
            sa.Column("default_theme", sa.String(length=16), nullable=False, server_default="avo"),
            sa.Column("icon_motion_enabled", sa.Boolean(), nullable=False, server_default=sa.text("true")),
            sa.Column("hero_badge_text", sa.String(length=120), nullable=False, server_default="🔥 عروض الأردن · تسليم فوري"),
            sa.Column("hero_title", sa.String(length=200), nullable=False, server_default="اشتراكات الذكاء الاصطناعي بأفضل سعر بالأردن"),
            sa.Column("hero_subtitle", sa.String(length=255), nullable=False, server_default="كليك CliQ · زين كاش · أورانج موني"),
            sa.Column("payment_methods", _json_type(), nullable=True),
            sa.Column("show_out_of_stock", sa.Boolean(), nullable=False, server_default=sa.text("true")),
            sa.Column("default_show_products", sa.Boolean(), nullable=False, server_default=sa.text("true")),
            sa.Column("recovery_enabled", sa.Boolean(), nullable=False, server_default=sa.text("true")),
            sa.Column("recovery_delay_minutes", sa.Integer(), nullable=False, server_default="3"),
            sa.Column("recovery_offer_mode", sa.String(length=20), nullable=False, server_default="direct_price"),
            sa.Column("recovery_discount_type", sa.String(length=16), nullable=False, server_default="percent"),
            sa.Column("recovery_discount_value", sa.Numeric(10, 2), nullable=False, server_default="10.00"),
            sa.Column("recovery_cooldown_hours", sa.Integer(), nullable=False, server_default="12"),
            sa.Column("recovery_expiry_minutes", sa.Integer(), nullable=False, server_default="30"),
            sa.Column("meta_pixel_id", sa.String(length=64), nullable=True),
            sa.Column("tiktok_pixel_id", sa.String(length=64), nullable=True),
            sa.Column("snap_pixel_id", sa.String(length=64), nullable=True),
            sa.Column("vapid_public_key", sa.Text(), nullable=True),
            sa.Column("vapid_private_key", sa.Text(), nullable=True),
            sa.Column("updated_at", sa.DateTime(timezone=True), nullable=False, server_default=sa.func.now()),
            sa.CheckConstraint("pricing_base IN ('cost', 'telegram_price')", name="ck_wss_pricing_base"),
            sa.CheckConstraint("default_theme IN ('avo', 'apple')", name="ck_wss_theme"),
            sa.CheckConstraint("recovery_offer_mode IN ('direct_price', 'promo_code')", name="ck_wss_recovery_mode"),
            sa.CheckConstraint("recovery_discount_type IN ('percent', 'fixed')", name="ck_wss_recovery_disc_type"),
        )

    if not insp.has_table("web_category_configs"):
        op.create_table(
            "web_category_configs",
            sa.Column("id", sa.Integer(), primary_key=True),
            sa.Column("category_id", sa.Integer(), sa.ForeignKey("categories.id", ondelete="CASCADE"), nullable=False, unique=True),
            sa.Column("is_visible", sa.Boolean(), nullable=False, server_default=sa.text("true")),
            sa.Column("custom_name", sa.String(length=120), nullable=True),
            sa.Column("brand_icon_key", sa.String(length=40), nullable=True),
            sa.Column("custom_icon_url", sa.String(length=500), nullable=True),
            sa.Column("sort_order", sa.Integer(), nullable=True),
            sa.Column("updated_at", sa.DateTime(timezone=True), nullable=False, server_default=sa.func.now()),
        )
        op.create_index("ix_web_category_configs_category_id", "web_category_configs", ["category_id"], unique=True)

    if not insp.has_table("web_product_configs"):
        op.create_table(
            "web_product_configs",
            sa.Column("id", sa.Integer(), primary_key=True),
            sa.Column("goods_id", sa.Integer(), sa.ForeignKey("goods.id", ondelete="CASCADE"), nullable=False, unique=True),
            sa.Column("is_visible", sa.Boolean(), nullable=False, server_default=sa.text("true")),
            sa.Column("custom_title", sa.String(length=140), nullable=True),
            sa.Column("custom_subtitle", sa.String(length=200), nullable=True),
            sa.Column("custom_description", sa.Text(), nullable=True),
            sa.Column("brand_icon_key", sa.String(length=40), nullable=True),
            sa.Column("pricing_mode", sa.String(length=20), nullable=False, server_default="auto"),
            sa.Column("custom_markup_percent", sa.Numeric(6, 2), nullable=True),
            sa.Column("manual_price_jod", sa.Numeric(12, 2), nullable=True),
            sa.Column("is_featured", sa.Boolean(), nullable=False, server_default=sa.text("false")),
            sa.Column("updated_at", sa.DateTime(timezone=True), nullable=False, server_default=sa.func.now()),
            sa.CheckConstraint("pricing_mode IN ('auto', 'markup_pct', 'fixed_jod')", name="ck_wpc_pricing_mode"),
        )
        op.create_index("ix_web_product_configs_goods_id", "web_product_configs", ["goods_id"], unique=True)

    if not insp.has_table("web_traffic_campaigns"):
        op.create_table(
            "web_traffic_campaigns",
            sa.Column("id", sa.Integer(), primary_key=True),
            sa.Column("code", sa.String(length=48), nullable=False, unique=True),
            sa.Column("name", sa.String(length=120), nullable=False),
            sa.Column("channel", sa.String(length=40), nullable=False, server_default="instagram"),
            sa.Column("notes", sa.String(length=255), nullable=True),
            sa.Column("total_clicks", sa.Integer(), nullable=False, server_default="0"),
            sa.Column("is_active", sa.Boolean(), nullable=False, server_default=sa.text("true")),
            sa.Column("created_at", sa.DateTime(timezone=True), nullable=False, server_default=sa.func.now()),
        )
        op.create_index("ix_web_traffic_campaigns_code", "web_traffic_campaigns", ["code"], unique=True)

    if not insp.has_table("web_visitors"):
        op.create_table(
            "web_visitors",
            sa.Column("id", sa.Integer(), primary_key=True),
            sa.Column("visitor_uid", sa.String(length=64), nullable=False, unique=True),
            sa.Column("acquisition_source", sa.String(length=64), nullable=True),
            sa.Column("utm_source", sa.String(length=64), nullable=True),
            sa.Column("utm_medium", sa.String(length=64), nullable=True),
            sa.Column("utm_campaign", sa.String(length=64), nullable=True),
            sa.Column("referrer", sa.String(length=255), nullable=True),
            sa.Column("phone", sa.String(length=32), nullable=True),
            sa.Column("customer_name", sa.String(length=120), nullable=True),
            sa.Column("device_type", sa.String(length=24), nullable=False, server_default="mobile"),
            sa.Column("page_views", sa.Integer(), nullable=False, server_default="1"),
            sa.Column("product_views", sa.Integer(), nullable=False, server_default="0"),
            sa.Column("checkout_opens", sa.Integer(), nullable=False, server_default="0"),
            sa.Column("total_orders", sa.Integer(), nullable=False, server_default="0"),
            sa.Column("total_spent_jod", sa.Numeric(12, 2), nullable=False, server_default="0.00"),
            sa.Column("push_subscription", _json_type(), nullable=True),
            sa.Column("last_recovery_shown_at", sa.DateTime(timezone=True), nullable=True),
            sa.Column("first_seen_at", sa.DateTime(timezone=True), nullable=False, server_default=sa.func.now()),
            sa.Column("last_seen_at", sa.DateTime(timezone=True), nullable=False, server_default=sa.func.now()),
        )
        op.create_index("ix_web_visitors_visitor_uid", "web_visitors", ["visitor_uid"], unique=True)
        op.create_index("ix_web_visitors_acquisition_source", "web_visitors", ["acquisition_source"], unique=False)
        op.create_index("ix_web_visitors_phone", "web_visitors", ["phone"], unique=False)
        op.create_index("ix_web_visitors_first_seen_at", "web_visitors", ["first_seen_at"], unique=False)
        op.create_index("ix_web_visitors_last_seen_at", "web_visitors", ["last_seen_at"], unique=False)

    if not insp.has_table("web_abandoned_intents"):
        op.create_table(
            "web_abandoned_intents",
            sa.Column("id", sa.Integer(), primary_key=True),
            sa.Column("visitor_id", sa.Integer(), sa.ForeignKey("web_visitors.id", ondelete="CASCADE"), nullable=False),
            sa.Column("goods_id", sa.Integer(), sa.ForeignKey("goods.id", ondelete="CASCADE"), nullable=False),
            sa.Column("quantity", sa.Integer(), nullable=False, server_default="1"),
            sa.Column("unit_price_jod", sa.Numeric(12, 2), nullable=False, server_default="0.00"),
            sa.Column("status", sa.String(length=20), nullable=False, server_default="open"),
            sa.Column("offer_price_jod", sa.Numeric(12, 2), nullable=True),
            sa.Column("offer_promo_code", sa.String(length=50), nullable=True),
            sa.Column("offer_expires_at", sa.DateTime(timezone=True), nullable=True),
            sa.Column("created_at", sa.DateTime(timezone=True), nullable=False, server_default=sa.func.now()),
            sa.Column("updated_at", sa.DateTime(timezone=True), nullable=False, server_default=sa.func.now()),
            sa.CheckConstraint("status IN ('open', 'offered', 'converted', 'expired')", name="ck_wai_status"),
        )
        op.create_index("ix_web_abandoned_intents_visitor_id", "web_abandoned_intents", ["visitor_id"], unique=False)
        op.create_index("ix_web_abandoned_intents_goods_id", "web_abandoned_intents", ["goods_id"], unique=False)
        op.create_index("ix_web_abandoned_intents_status", "web_abandoned_intents", ["status"], unique=False)
        op.create_index("ix_web_abandoned_intents_created_at", "web_abandoned_intents", ["created_at"], unique=False)

    if not insp.has_table("web_orders"):
        op.create_table(
            "web_orders",
            sa.Column("id", sa.Integer(), primary_key=True),
            sa.Column("public_id", sa.String(length=32), nullable=False, unique=True),
            sa.Column("visitor_id", sa.Integer(), sa.ForeignKey("web_visitors.id", ondelete="SET NULL"), nullable=True),
            sa.Column("goods_id", sa.Integer(), sa.ForeignKey("goods.id", ondelete="SET NULL"), nullable=True),
            sa.Column("product_name_snapshot", sa.String(length=160), nullable=False),
            sa.Column("quantity", sa.Integer(), nullable=False, server_default="1"),
            sa.Column("original_unit_price_jod", sa.Numeric(12, 2), nullable=False),
            sa.Column("unit_price_jod", sa.Numeric(12, 2), nullable=False),
            sa.Column("subtotal_jod", sa.Numeric(12, 2), nullable=False),
            sa.Column("sale_campaign_id", sa.Integer(), nullable=True),
            sa.Column("sale_discount_jod", sa.Numeric(12, 2), nullable=False, server_default="0.00"),
            sa.Column("promo_code", sa.String(length=50), nullable=True),
            sa.Column("promo_discount_jod", sa.Numeric(12, 2), nullable=False, server_default="0.00"),
            sa.Column("recovery_discount_jod", sa.Numeric(12, 2), nullable=False, server_default="0.00"),
            sa.Column("total_jod", sa.Numeric(12, 2), nullable=False),
            sa.Column("cost_usd_snapshot", sa.Numeric(12, 4), nullable=True),
            sa.Column("payment_method", sa.String(length=40), nullable=False, server_default="cliq"),
            sa.Column("customer_phone", sa.String(length=32), nullable=True),
            sa.Column("customer_name", sa.String(length=120), nullable=True),
            sa.Column("customer_note", sa.String(length=300), nullable=True),
            sa.Column("acquisition_source", sa.String(length=64), nullable=True),
            sa.Column("status", sa.String(length=24), nullable=False, server_default="pending_whatsapp"),
            sa.Column("admin_notes", sa.Text(), nullable=True),
            sa.Column("created_at", sa.DateTime(timezone=True), nullable=False, server_default=sa.func.now()),
            sa.Column("updated_at", sa.DateTime(timezone=True), nullable=False, server_default=sa.func.now()),
            sa.Column("completed_at", sa.DateTime(timezone=True), nullable=True),
            sa.CheckConstraint("status IN ('pending_whatsapp', 'paid', 'completed', 'cancelled')", name="ck_wo_status"),
            sa.CheckConstraint("quantity >= 1", name="ck_wo_qty_pos"),
        )
        op.create_index("ix_web_orders_public_id", "web_orders", ["public_id"], unique=True)
        op.create_index("ix_web_orders_visitor_id", "web_orders", ["visitor_id"], unique=False)
        op.create_index("ix_web_orders_goods_id", "web_orders", ["goods_id"], unique=False)
        op.create_index("ix_web_orders_sale_campaign_id", "web_orders", ["sale_campaign_id"], unique=False)
        op.create_index("ix_web_orders_promo_code", "web_orders", ["promo_code"], unique=False)
        op.create_index("ix_web_orders_customer_phone", "web_orders", ["customer_phone"], unique=False)
        op.create_index("ix_web_orders_acquisition_source", "web_orders", ["acquisition_source"], unique=False)
        op.create_index("ix_web_orders_status", "web_orders", ["status"], unique=False)
        op.create_index("ix_web_orders_created_at", "web_orders", ["created_at"], unique=False)

    if not insp.has_table("web_restock_alerts"):
        op.create_table(
            "web_restock_alerts",
            sa.Column("id", sa.Integer(), primary_key=True),
            sa.Column("goods_id", sa.Integer(), sa.ForeignKey("goods.id", ondelete="CASCADE"), nullable=False),
            sa.Column("visitor_id", sa.Integer(), sa.ForeignKey("web_visitors.id", ondelete="SET NULL"), nullable=True),
            sa.Column("phone", sa.String(length=32), nullable=True),
            sa.Column("notified", sa.Boolean(), nullable=False, server_default=sa.text("false")),
            sa.Column("created_at", sa.DateTime(timezone=True), nullable=False, server_default=sa.func.now()),
        )
        op.create_index("ix_web_restock_alerts_goods_id", "web_restock_alerts", ["goods_id"], unique=False)
        op.create_index("ix_web_restock_alerts_visitor_id", "web_restock_alerts", ["visitor_id"], unique=False)
        op.create_index("ix_web_restock_alerts_phone", "web_restock_alerts", ["phone"], unique=False)
        op.create_index("ix_web_restock_alerts_created_at", "web_restock_alerts", ["created_at"], unique=False)


def downgrade() -> None:
    bind = op.get_bind()
    insp = sa.inspect(bind)
    for tbl in (
        "web_restock_alerts",
        "web_orders",
        "web_abandoned_intents",
        "web_visitors",
        "web_traffic_campaigns",
        "web_product_configs",
        "web_category_configs",
        "web_store_settings",
    ):
        if insp.has_table(tbl):
            op.drop_table(tbl)
