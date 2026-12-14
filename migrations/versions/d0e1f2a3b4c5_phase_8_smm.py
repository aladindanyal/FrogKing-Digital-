"""Phase 8: SMM Provider Core, Product Mapping, and Durable SMM Orders with Auto-Refunds.

Revision ID: d0e1f2a3b4c5
Revises: c9d0e1f2a3b4
Create Date: 2026-12-14 19:45:00.000000
"""

from alembic import op
import sqlalchemy as sa


revision = "d0e1f2a3b4c5"
down_revision = "c9d0e1f2a3b4"
branch_labels = None
depends_on = None


def upgrade() -> None:
    op.create_table(
        "smm_providers",
        sa.Column("id", sa.Integer(), primary_key=True),
        sa.Column("name", sa.String(length=100), nullable=False, unique=True),
        sa.Column("api_url", sa.String(length=500), nullable=False),
        sa.Column("api_key", sa.String(length=255), nullable=False),
        sa.Column("is_enabled", sa.Boolean(), nullable=False, server_default=sa.text("true")),
        sa.Column("last_balance", sa.String(length=64), nullable=True),
        sa.Column("last_checked_at", sa.DateTime(timezone=True), nullable=True),
        sa.Column("created_at", sa.DateTime(timezone=True), nullable=False, server_default=sa.func.now()),
        sa.Column("updated_at", sa.DateTime(timezone=True), nullable=False, server_default=sa.func.now()),
    )

    op.create_table(
        "smm_product_mappings",
        sa.Column("id", sa.Integer(), primary_key=True),
        sa.Column("item_id", sa.Integer(), sa.ForeignKey("goods.id", ondelete="CASCADE"), nullable=False, unique=True),
        sa.Column("provider_id", sa.Integer(), sa.ForeignKey("smm_providers.id", ondelete="CASCADE"), nullable=False),
        sa.Column("service_id", sa.String(length=64), nullable=False),
        sa.Column("min_quantity", sa.Integer(), nullable=False, server_default=sa.text("10")),
        sa.Column("max_quantity", sa.Integer(), nullable=False, server_default=sa.text("100000")),
        sa.Column("rate_per_1000", sa.Numeric(12, 4), nullable=True),
        sa.Column("is_enabled", sa.Boolean(), nullable=False, server_default=sa.text("true")),
        sa.Column("created_at", sa.DateTime(timezone=True), nullable=False, server_default=sa.func.now()),
        sa.Column("updated_at", sa.DateTime(timezone=True), nullable=False, server_default=sa.func.now()),
        sa.CheckConstraint("min_quantity >= 1", name="ck_smm_mapping_min_qty"),
        sa.CheckConstraint("max_quantity >= min_quantity", name="ck_smm_mapping_max_qty"),
    )
    op.create_index("ix_smm_product_mappings_item_id", "smm_product_mappings", ["item_id"])
    op.create_index("ix_smm_product_mappings_provider_id", "smm_product_mappings", ["provider_id"])

    op.create_table(
        "smm_orders",
        sa.Column("id", sa.Integer(), primary_key=True),
        sa.Column("public_id", sa.String(length=32), nullable=False, unique=True),
        sa.Column("user_id", sa.BigInteger(), sa.ForeignKey("users.telegram_id", ondelete="CASCADE"), nullable=False),
        sa.Column("item_id", sa.Integer(), sa.ForeignKey("goods.id", ondelete="SET NULL"), nullable=True),
        sa.Column("item_name_snapshot", sa.String(length=255), nullable=False),
        sa.Column("provider_id", sa.Integer(), sa.ForeignKey("smm_providers.id", ondelete="SET NULL"), nullable=True),
        sa.Column("service_id", sa.String(length=64), nullable=False),
        sa.Column("target_link", sa.String(length=1000), nullable=False),
        sa.Column("quantity", sa.Integer(), nullable=False),
        sa.Column("total_cost", sa.Numeric(12, 2), nullable=False),
        sa.Column("provider_order_id", sa.String(length=128), nullable=True),
        sa.Column("status", sa.String(length=32), nullable=False, server_default="pending_submit"),
        sa.Column("remains", sa.Integer(), nullable=True),
        sa.Column("start_count", sa.Integer(), nullable=True),
        sa.Column("refunded_amount", sa.Numeric(12, 2), nullable=False, server_default=sa.text("0")),
        sa.Column("refund_applied", sa.Boolean(), nullable=False, server_default=sa.text("false")),
        sa.Column("error_message", sa.String(length=500), nullable=True),
        sa.Column("notified_terminal", sa.Boolean(), nullable=False, server_default=sa.text("false")),
        sa.Column("created_at", sa.DateTime(timezone=True), nullable=False, server_default=sa.func.now()),
        sa.Column("updated_at", sa.DateTime(timezone=True), nullable=False, server_default=sa.func.now()),
        sa.Column("completed_at", sa.DateTime(timezone=True), nullable=True),
        sa.CheckConstraint(
            "status IN ('pending_submit', 'submitted', 'in_progress', 'processing', 'completed', 'partial', 'canceled', 'failed')",
            name="ck_smm_order_status",
        ),
        sa.CheckConstraint("quantity >= 1", name="ck_smm_order_qty_pos"),
        sa.CheckConstraint("total_cost > 0", name="ck_smm_order_cost_pos"),
        sa.CheckConstraint("refunded_amount >= 0", name="ck_smm_order_refund_nonneg"),
    )
    op.create_index("ix_smm_orders_public_id", "smm_orders", ["public_id"])
    op.create_index("ix_smm_orders_user_id", "smm_orders", ["user_id"])
    op.create_index("ix_smm_orders_provider_id", "smm_orders", ["provider_id"])
    op.create_index("ix_smm_orders_provider_order_id", "smm_orders", ["provider_order_id"])
    op.create_index("ix_smm_orders_status", "smm_orders", ["status"])


def downgrade() -> None:
    op.drop_table("smm_orders")
    op.drop_table("smm_product_mappings")
    op.drop_table("smm_providers")
