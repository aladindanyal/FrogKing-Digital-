"""Add product_button_stock_mode to store_settings.

Revision ID: o1d2e3f4g5h7
Revises: n0c1d2e3f4g6
Create Date: 2026-12-23
"""

from alembic import op
import sqlalchemy as sa


revision = "o1d2e3f4g5h7"
down_revision = "n0c1d2e3f4g6"
branch_labels = None
depends_on = None


def upgrade() -> None:
    bind = op.get_bind()
    inspector = sa.inspect(bind)
    tables = set(inspector.get_table_names())

    if "store_settings" in tables:
        cols = {c["name"] for c in inspector.get_columns("store_settings")}
        if "product_button_stock_mode" not in cols:
            op.add_column(
                "store_settings",
                sa.Column(
                    "product_button_stock_mode",
                    sa.String(16),
                    nullable=False,
                    server_default="hidden",
                ),
            )


def downgrade() -> None:
    bind = op.get_bind()
    inspector = sa.inspect(bind)
    tables = set(inspector.get_table_names())

    if "store_settings" in tables:
        cols = {c["name"] for c in inspector.get_columns("store_settings")}
        if "product_button_stock_mode" in cols:
            op.drop_column("store_settings", "product_button_stock_mode")
