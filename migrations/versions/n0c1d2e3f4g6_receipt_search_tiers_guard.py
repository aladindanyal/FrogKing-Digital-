"""Add welcome_card_style, shop_search_emoji_id, supplier price alert/margin guard, and supplier price_markup_tiers.

Revision ID: n0c1d2e3f4g6
Revises: m9b0c1d2e3f5
Create Date: 2026-12-22
"""

from alembic import op
import sqlalchemy as sa
from sqlalchemy.dialects import postgresql


revision = "n0c1d2e3f4g6"
down_revision = "m9b0c1d2e3f5"
branch_labels = None
depends_on = None


def upgrade() -> None:
    bind = op.get_bind()
    inspector = sa.inspect(bind)
    tables = set(inspector.get_table_names())

    if "store_settings" in tables:
        cols = {c["name"] for c in inspector.get_columns("store_settings")}
        if "welcome_card_style" not in cols:
            op.add_column(
                "store_settings",
                sa.Column("welcome_card_style", sa.String(24), nullable=False, server_default="quote"),
            )
        if "shop_search_emoji_id" not in cols:
            op.add_column(
                "store_settings",
                sa.Column("shop_search_emoji_id", sa.String(64), nullable=True),
            )
        if "supplier_price_alert_enabled" not in cols:
            op.add_column(
                "store_settings",
                sa.Column("supplier_price_alert_enabled", sa.Boolean(), nullable=False, server_default=sa.text("true")),
            )
        if "supplier_margin_guard_enabled" not in cols:
            op.add_column(
                "store_settings",
                sa.Column("supplier_margin_guard_enabled", sa.Boolean(), nullable=False, server_default=sa.text("true")),
            )

    if "digital_suppliers" in tables:
        scols = {c["name"] for c in inspector.get_columns("digital_suppliers")}
        if "price_markup_tiers" not in scols:
            json_type = sa.JSON().with_variant(postgresql.JSONB(), "postgresql")
            op.add_column(
                "digital_suppliers",
                sa.Column("price_markup_tiers", json_type, nullable=True),
            )


def downgrade() -> None:
    bind = op.get_bind()
    inspector = sa.inspect(bind)
    tables = set(inspector.get_table_names())

    if "digital_suppliers" in tables:
        scols = {c["name"] for c in inspector.get_columns("digital_suppliers")}
        if "price_markup_tiers" in scols:
            op.drop_column("digital_suppliers", "price_markup_tiers")

    if "store_settings" in tables:
        cols = {c["name"] for c in inspector.get_columns("store_settings")}
        for col in (
            "supplier_margin_guard_enabled",
            "supplier_price_alert_enabled",
            "shop_search_emoji_id",
            "welcome_card_style",
        ):
            if col in cols:
                op.drop_column("store_settings", col)
