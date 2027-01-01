"""Add flexible customer_input_mode on WebProductConfig (auto | none | email | email_password | custom).

Revision ID: d6s7t8u9v0w2
Revises: c5r6s7t8u9v1
Create Date: 2027-01-01 20:05:00.000000
"""

from typing import Sequence, Union

from alembic import op
import sqlalchemy as sa


revision: str = "d6s7t8u9v0w2"
down_revision: Union[str, None] = "c5r6s7t8u9v1"
branch_labels: Union[str, Sequence[str], None] = None
depends_on: Union[str, Sequence[str], None] = None


def _has_column(insp, table: str, col: str) -> bool:
    if not insp.has_table(table):
        return False
    return any(c["name"] == col for c in insp.get_columns(table))


def upgrade() -> None:
    bind = op.get_bind()
    insp = sa.inspect(bind)
    if insp.has_table("web_product_configs") and not _has_column(insp, "web_product_configs", "customer_input_mode"):
        op.add_column(
            "web_product_configs",
            sa.Column("customer_input_mode", sa.String(length=24), nullable=False, server_default="auto"),
        )


def downgrade() -> None:
    bind = op.get_bind()
    insp = sa.inspect(bind)
    if insp.has_table("web_product_configs") and _has_column(insp, "web_product_configs", "customer_input_mode"):
        op.drop_column("web_product_configs", "customer_input_mode")
