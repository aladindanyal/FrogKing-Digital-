"""Add requires_customer_email & customer_input_label on WebProductConfig, and customer_email on WebOrder.

Revision ID: b4q5r6s7t8u0
Revises: a3p4q5r6s7t9
Create Date: 2026-12-31 02:35:00.000000
"""

from typing import Sequence, Union

from alembic import op
import sqlalchemy as sa


revision: str = "b4q5r6s7t8u0"
down_revision: Union[str, None] = "a3p4q5r6s7t9"
branch_labels: Union[str, Sequence[str], None] = None
depends_on: Union[str, Sequence[str], None] = None


def _has_column(insp, table: str, col: str) -> bool:
    if not insp.has_table(table):
        return False
    return any(c["name"] == col for c in insp.get_columns(table))


def upgrade() -> None:
    bind = op.get_bind()
    insp = sa.inspect(bind)

    if insp.has_table("web_product_configs"):
        if not _has_column(insp, "web_product_configs", "requires_customer_email"):
            op.add_column(
                "web_product_configs",
                sa.Column("requires_customer_email", sa.Boolean(), nullable=False, server_default=sa.text("false")),
            )
        if not _has_column(insp, "web_product_configs", "customer_input_label"):
            op.add_column(
                "web_product_configs",
                sa.Column("customer_input_label", sa.String(length=160), nullable=True),
            )

    if insp.has_table("web_orders"):
        if not _has_column(insp, "web_orders", "customer_email"):
            op.add_column(
                "web_orders",
                sa.Column("customer_email", sa.String(length=200), nullable=True),
            )


def downgrade() -> None:
    bind = op.get_bind()
    insp = sa.inspect(bind)

    if insp.has_table("web_orders") and _has_column(insp, "web_orders", "customer_email"):
        op.drop_column("web_orders", "customer_email")
    if insp.has_table("web_product_configs"):
        if _has_column(insp, "web_product_configs", "customer_input_label"):
            op.drop_column("web_product_configs", "customer_input_label")
        if _has_column(insp, "web_product_configs", "requires_customer_email"):
            op.drop_column("web_product_configs", "requires_customer_email")
