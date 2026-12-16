"""Add encrypted API key & secret columns to payment_provider_settings for Bybit/Binance Read-Only API.

Revision ID: a7b8c9d0e1f3
Revises: f6a7b8c9d0e2
Create Date: 2026-12-16
"""

from alembic import op
import sqlalchemy as sa


revision = "a7b8c9d0e1f3"
down_revision = "f6a7b8c9d0e2"
branch_labels = None
depends_on = None


def upgrade() -> None:
    bind = op.get_bind()
    inspector = sa.inspect(bind)
    cols = {c["name"] for c in inspector.get_columns("payment_provider_settings")}
    if "api_key_encrypted" not in cols:
        op.add_column("payment_provider_settings", sa.Column("api_key_encrypted", sa.Text(), nullable=True))
    if "api_secret_encrypted" not in cols:
        op.add_column("payment_provider_settings", sa.Column("api_secret_encrypted", sa.Text(), nullable=True))


def downgrade() -> None:
    bind = op.get_bind()
    inspector = sa.inspect(bind)
    cols = {c["name"] for c in inspector.get_columns("payment_provider_settings")}
    if "api_secret_encrypted" in cols:
        op.drop_column("payment_provider_settings", "api_secret_encrypted")
    if "api_key_encrypted" in cols:
        op.drop_column("payment_provider_settings", "api_key_encrypted")
