"""Add show_category_stock_count toggle to store_settings.

Revision ID: l8a9b0c1d2e4
Revises: k7f8a9b0c1d3
Create Date: 2026-12-21
"""

from alembic import op
import sqlalchemy as sa


revision = "l8a9b0c1d2e4"
down_revision = "k7f8a9b0c1d3"
branch_labels = None
depends_on = None


def upgrade() -> None:
    bind = op.get_bind()
    inspector = sa.inspect(bind)
    if "store_settings" not in set(inspector.get_table_names()):
        return
    cols = {c["name"] for c in inspector.get_columns("store_settings")}
    if "show_category_stock_count" not in cols:
        op.add_column(
            "store_settings",
            sa.Column(
                "show_category_stock_count",
                sa.Boolean(),
                nullable=False,
                server_default=sa.text("true"),
            ),
        )


def downgrade() -> None:
    bind = op.get_bind()
    inspector = sa.inspect(bind)
    if "store_settings" not in set(inspector.get_table_names()):
        return
    cols = {c["name"] for c in inspector.get_columns("store_settings")}
    if "show_category_stock_count" in cols:
        op.drop_column("store_settings", "show_category_stock_count")
