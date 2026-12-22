"""Add nav/pagination button styles & icons to store_settings and min/max price range to discount_campaigns.

Revision ID: m9b0c1d2e3f5
Revises: l8a9b0c1d2e4
Create Date: 2026-12-22
"""

from alembic import op
import sqlalchemy as sa


revision = "m9b0c1d2e3f5"
down_revision = "l8a9b0c1d2e4"
branch_labels = None
depends_on = None


def upgrade() -> None:
    bind = op.get_bind()
    inspector = sa.inspect(bind)
    tables = set(inspector.get_table_names())

    if "store_settings" in tables:
        cols = {c["name"] for c in inspector.get_columns("store_settings")}
        if "nav_button_style" not in cols:
            op.add_column(
                "store_settings",
                sa.Column("nav_button_style", sa.String(16), nullable=False, server_default="primary"),
            )
        if "pagination_button_style" not in cols:
            op.add_column(
                "store_settings",
                sa.Column("pagination_button_style", sa.String(16), nullable=False, server_default="primary"),
            )
        if "nav_back_emoji_id" not in cols:
            op.add_column("store_settings", sa.Column("nav_back_emoji_id", sa.String(64), nullable=True))
        if "nav_home_emoji_id" not in cols:
            op.add_column("store_settings", sa.Column("nav_home_emoji_id", sa.String(64), nullable=True))

    if "discount_campaigns" in tables:
        dcols = {c["name"] for c in inspector.get_columns("discount_campaigns")}
        if "min_price" not in dcols:
            op.add_column("discount_campaigns", sa.Column("min_price", sa.Numeric(12, 2), nullable=True))
        if "max_price" not in dcols:
            op.add_column("discount_campaigns", sa.Column("max_price", sa.Numeric(12, 2), nullable=True))


def downgrade() -> None:
    bind = op.get_bind()
    inspector = sa.inspect(bind)
    tables = set(inspector.get_table_names())

    if "discount_campaigns" in tables:
        dcols = {c["name"] for c in inspector.get_columns("discount_campaigns")}
        for col in ("max_price", "min_price"):
            if col in dcols:
                op.drop_column("discount_campaigns", col)

    if "store_settings" in tables:
        cols = {c["name"] for c in inspector.get_columns("store_settings")}
        for col in ("nav_home_emoji_id", "nav_back_emoji_id", "pagination_button_style", "nav_button_style"):
            if col in cols:
                op.drop_column("store_settings", col)
