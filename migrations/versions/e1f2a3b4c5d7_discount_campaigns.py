"""Add discount_campaigns table for Flash Sales / Store-Wide, Category & Product discounts.

Revision ID: e1f2a3b4c5d7
Revises: d0e1f2a3b4c6
Create Date: 2026-12-17
"""

from alembic import op
import sqlalchemy as sa


revision = "e1f2a3b4c5d7"
down_revision = "d0e1f2a3b4c6"
branch_labels = None
depends_on = None


def upgrade() -> None:
    bind = op.get_bind()
    inspector = sa.inspect(bind)
    tables = set(inspector.get_table_names())
    if "discount_campaigns" not in tables:
        op.create_table(
            "discount_campaigns",
            sa.Column("id", sa.Integer(), primary_key=True),
            sa.Column("name", sa.String(length=140), nullable=False),
            sa.Column("discount_percent", sa.Numeric(5, 2), nullable=False),
            sa.Column("scope_type", sa.String(length=24), nullable=False, server_default="all"),
            sa.Column("category_ids", sa.JSON(), nullable=True),
            sa.Column("product_ids", sa.JSON(), nullable=True),
            sa.Column("allow_promo_stacking", sa.Boolean(), nullable=False, server_default=sa.text("false")),
            sa.Column("is_active", sa.Boolean(), nullable=False, server_default=sa.text("true")),
            sa.Column("starts_at", sa.DateTime(timezone=True), nullable=True),
            sa.Column("ends_at", sa.DateTime(timezone=True), nullable=True),
            sa.Column("announced_channel_at", sa.DateTime(timezone=True), nullable=True),
            sa.Column("announced_broadcast_id", sa.Integer(), nullable=True),
            sa.Column("created_at", sa.DateTime(timezone=True), nullable=False, server_default=sa.func.now()),
            sa.Column("updated_at", sa.DateTime(timezone=True), nullable=False, server_default=sa.func.now()),
            sa.CheckConstraint("scope_type IN ('all', 'categories', 'products')", name="ck_dc_scope_type"),
            sa.CheckConstraint("discount_percent > 0 AND discount_percent <= 95", name="ck_dc_discount_pct"),
        )
        op.create_index("ix_discount_campaigns_is_active", "discount_campaigns", ["is_active"])
        op.create_index("ix_discount_campaigns_ends_at", "discount_campaigns", ["ends_at"])


def downgrade() -> None:
    bind = op.get_bind()
    inspector = sa.inspect(bind)
    tables = set(inspector.get_table_names())
    if "discount_campaigns" in tables:
        op.drop_table("discount_campaigns")
