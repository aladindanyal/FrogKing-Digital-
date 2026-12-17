"""Add instant owner Telegram alert toggle columns to growth_settings.

Revision ID: f2a3b4c5d6e8
Revises: e1f2a3b4c5d7
Create Date: 2026-12-17
"""

from alembic import op
import sqlalchemy as sa


revision = "f2a3b4c5d6e8"
down_revision = "e1f2a3b4c5d7"
branch_labels = None
depends_on = None


def upgrade() -> None:
    bind = op.get_bind()
    inspector = sa.inspect(bind)
    if "growth_settings" not in set(inspector.get_table_names()):
        return

    existing = {c["name"] for c in inspector.get_columns("growth_settings")}

    if "notify_owner_orders" not in existing:
        op.add_column(
            "growth_settings",
            sa.Column("notify_owner_orders", sa.Boolean(), nullable=False, server_default=sa.text("true")),
        )
    if "notify_owner_topups" not in existing:
        op.add_column(
            "growth_settings",
            sa.Column("notify_owner_topups", sa.Boolean(), nullable=False, server_default=sa.text("true")),
        )
    if "notify_owner_low_stock" not in existing:
        op.add_column(
            "growth_settings",
            sa.Column("notify_owner_low_stock", sa.Boolean(), nullable=False, server_default=sa.text("true")),
        )
    if "owner_low_stock_threshold" not in existing:
        op.add_column(
            "growth_settings",
            sa.Column("owner_low_stock_threshold", sa.Integer(), nullable=False, server_default="3"),
        )


def downgrade() -> None:
    bind = op.get_bind()
    inspector = sa.inspect(bind)
    if "growth_settings" not in set(inspector.get_table_names()):
        return

    existing = {c["name"] for c in inspector.get_columns("growth_settings")}
    for col in (
        "owner_low_stock_threshold",
        "notify_owner_low_stock",
        "notify_owner_topups",
        "notify_owner_orders",
    ):
        if col in existing:
            op.drop_column("growth_settings", col)
