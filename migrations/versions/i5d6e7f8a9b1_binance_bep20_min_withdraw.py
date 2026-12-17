"""Add configurable binance_bep20_min_withdraw column to growth_settings (default $5.00).

Revision ID: i5d6e7f8a9b1
Revises: h4c5d6e7f8a0
Create Date: 2026-12-18
"""

from alembic import op
import sqlalchemy as sa


revision = "i5d6e7f8a9b1"
down_revision = "h4c5d6e7f8a0"
branch_labels = None
depends_on = None


def upgrade() -> None:
    bind = op.get_bind()
    inspector = sa.inspect(bind)
    if "growth_settings" not in set(inspector.get_table_names()):
        return

    cols = {c["name"] for c in inspector.get_columns("growth_settings")}
    if "binance_bep20_min_withdraw" not in cols:
        op.add_column(
            "growth_settings",
            sa.Column("binance_bep20_min_withdraw", sa.Numeric(10, 2), nullable=False, server_default="5.00"),
        )


def downgrade() -> None:
    bind = op.get_bind()
    inspector = sa.inspect(bind)
    if "growth_settings" not in set(inspector.get_table_names()):
        return

    cols = {c["name"] for c in inspector.get_columns("growth_settings")}
    if "binance_bep20_min_withdraw" in cols:
        op.drop_column("growth_settings", "binance_bep20_min_withdraw")
