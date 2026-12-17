"""Add price_tiers JSONB column to goods and remote_price_tiers JSONB column to digital_supplier_products.

Revision ID: g3b4c5d6e7f9
Revises: f2a3b4c5d6e8
Create Date: 2026-12-17
"""

from alembic import op
import sqlalchemy as sa
from sqlalchemy.dialects import postgresql


revision = "g3b4c5d6e7f9"
down_revision = "f2a3b4c5d6e8"
branch_labels = None
depends_on = None


def upgrade() -> None:
    bind = op.get_bind()
    inspector = sa.inspect(bind)
    tables = set(inspector.get_table_names())
    json_type = sa.JSON().with_variant(postgresql.JSONB(), "postgresql")

    if "goods" in tables:
        goods_cols = {c["name"] for c in inspector.get_columns("goods")}
        if "price_tiers" not in goods_cols:
            op.add_column("goods", sa.Column("price_tiers", json_type, nullable=True))

    if "digital_supplier_products" in tables:
        dsp_cols = {c["name"] for c in inspector.get_columns("digital_supplier_products")}
        if "remote_price_tiers" not in dsp_cols:
            op.add_column("digital_supplier_products", sa.Column("remote_price_tiers", json_type, nullable=True))


def downgrade() -> None:
    bind = op.get_bind()
    inspector = sa.inspect(bind)
    tables = set(inspector.get_table_names())

    if "digital_supplier_products" in tables:
        dsp_cols = {c["name"] for c in inspector.get_columns("digital_supplier_products")}
        if "remote_price_tiers" in dsp_cols:
            op.drop_column("digital_supplier_products", "remote_price_tiers")

    if "goods" in tables:
        goods_cols = {c["name"] for c in inspector.get_columns("goods")}
        if "price_tiers" in goods_cols:
            op.drop_column("goods", "price_tiers")
