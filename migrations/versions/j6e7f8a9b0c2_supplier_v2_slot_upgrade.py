"""Add remote_product_type & remote_requirements to digital_supplier_products and allow processing status on digital_supplier_orders.

Revision ID: j6e7f8a9b0c2
Revises: i5d6e7f8a9b1
Create Date: 2026-12-21
"""

from alembic import op
import sqlalchemy as sa
from sqlalchemy.dialects import postgresql


revision = "j6e7f8a9b0c2"
down_revision = "i5d6e7f8a9b1"
branch_labels = None
depends_on = None


def upgrade() -> None:
    bind = op.get_bind()
    inspector = sa.inspect(bind)
    tables = set(inspector.get_table_names())

    if "digital_supplier_products" in tables:
        cols = {c["name"] for c in inspector.get_columns("digital_supplier_products")}
        if "remote_product_type" not in cols:
            op.add_column(
                "digital_supplier_products",
                sa.Column(
                    "remote_product_type",
                    sa.String(length=32),
                    nullable=False,
                    server_default="account",
                ),
            )
        if "remote_requirements" not in cols:
            json_type = sa.JSON().with_variant(postgresql.JSONB(astext_type=sa.Text()), "postgresql")
            op.add_column(
                "digital_supplier_products",
                sa.Column("remote_requirements", json_type, nullable=True),
            )

    if "digital_supplier_orders" in tables:
        dialect = bind.dialect.name
        if dialect == "postgresql":
            checks = {ck["name"] for ck in inspector.get_check_constraints("digital_supplier_orders")}
            if "ck_dso_status" in checks:
                op.drop_constraint("ck_dso_status", "digital_supplier_orders", type_="check")
            op.create_check_constraint(
                "ck_dso_status",
                "digital_supplier_orders",
                "status IN ('processing', 'completed', 'failed', 'refunded')",
            )


def downgrade() -> None:
    bind = op.get_bind()
    inspector = sa.inspect(bind)
    tables = set(inspector.get_table_names())

    if "digital_supplier_orders" in tables and bind.dialect.name == "postgresql":
        checks = {ck["name"] for ck in inspector.get_check_constraints("digital_supplier_orders")}
        if "ck_dso_status" in checks:
            op.drop_constraint("ck_dso_status", "digital_supplier_orders", type_="check")
        op.create_check_constraint(
            "ck_dso_status",
            "digital_supplier_orders",
            "status IN ('completed', 'failed', 'refunded')",
        )

    if "digital_supplier_products" in tables:
        cols = {c["name"] for c in inspector.get_columns("digital_supplier_products")}
        if "remote_requirements" in cols:
            op.drop_column("digital_supplier_products", "remote_requirements")
        if "remote_product_type" in cols:
            op.drop_column("digital_supplier_products", "remote_product_type")
