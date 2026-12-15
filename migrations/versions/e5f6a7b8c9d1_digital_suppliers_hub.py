"""Digital Suppliers Hub: multi-supplier API dropshipping tables (digital_suppliers, digital_supplier_products, digital_supplier_orders)."""

from alembic import op
import sqlalchemy as sa


revision = "e5f6a7b8c9d1"
down_revision = "d4e5f6a7b8c0"
branch_labels = None
depends_on = None


def upgrade() -> None:
    bind = op.get_bind()
    inspector = sa.inspect(bind)
    tables = set(inspector.get_table_names())

    if "digital_suppliers" not in tables:
        op.create_table(
            "digital_suppliers",
            sa.Column("id", sa.Integer(), primary_key=True),
            sa.Column("name", sa.String(length=120), nullable=False, unique=True),
            sa.Column("adapter_type", sa.String(length=40), nullable=False, server_default="warzone_v1"),
            sa.Column("base_url", sa.String(length=512), nullable=False),
            sa.Column("api_key_encrypted", sa.Text(), nullable=False),
            sa.Column("auth_header", sa.String(length=64), nullable=False, server_default="X-API-Key"),
            sa.Column("is_enabled", sa.Boolean(), nullable=False, server_default=sa.text("true")),
            sa.Column("default_markup_percent", sa.Numeric(6, 2), nullable=False, server_default="25.00"),
            sa.Column("default_fixed_markup", sa.Numeric(10, 2), nullable=False, server_default="0.00"),
            sa.Column("auto_sync_enabled", sa.Boolean(), nullable=False, server_default=sa.text("true")),
            sa.Column("last_balance", sa.Numeric(12, 4), nullable=True),
            sa.Column("last_balance_currency", sa.String(length=16), nullable=False, server_default="USD"),
            sa.Column("last_sync_at", sa.DateTime(timezone=True), nullable=True),
            sa.Column("last_error", sa.Text(), nullable=True),
            sa.Column("created_at", sa.DateTime(timezone=True), nullable=False, server_default=sa.func.now()),
            sa.Column("updated_at", sa.DateTime(timezone=True), nullable=False, server_default=sa.func.now()),
        )

    if "digital_supplier_products" not in tables:
        op.create_table(
            "digital_supplier_products",
            sa.Column("id", sa.Integer(), primary_key=True),
            sa.Column("goods_id", sa.Integer(), sa.ForeignKey("goods.id", ondelete="CASCADE"), nullable=False, unique=True),
            sa.Column("supplier_id", sa.Integer(), sa.ForeignKey("digital_suppliers.id", ondelete="CASCADE"), nullable=False),
            sa.Column("remote_service_id", sa.String(length=128), nullable=False),
            sa.Column("remote_name", sa.String(length=255), nullable=True),
            sa.Column("remote_unit_price", sa.Numeric(12, 4), nullable=True),
            sa.Column("remote_stock", sa.Integer(), nullable=False, server_default="0"),
            sa.Column("remote_orderable", sa.Boolean(), nullable=False, server_default=sa.text("true")),
            sa.Column("markup_mode", sa.String(length=20), nullable=False, server_default="percent"),
            sa.Column("markup_value", sa.Numeric(10, 2), nullable=False, server_default="25.00"),
            sa.Column("auto_price_sync", sa.Boolean(), nullable=False, server_default=sa.text("true")),
            sa.Column("is_enabled", sa.Boolean(), nullable=False, server_default=sa.text("true")),
            sa.Column("last_synced_at", sa.DateTime(timezone=True), nullable=True),
            sa.Column("created_at", sa.DateTime(timezone=True), nullable=False, server_default=sa.func.now()),
            sa.Column("updated_at", sa.DateTime(timezone=True), nullable=False, server_default=sa.func.now()),
            sa.CheckConstraint("markup_mode IN ('percent', 'fixed', 'manual')", name="ck_dsp_markup_mode"),
        )
        op.create_index("ix_dsp_goods_id", "digital_supplier_products", ["goods_id"], unique=True)
        op.create_index("ix_dsp_supplier_id", "digital_supplier_products", ["supplier_id"])
        op.create_index("ix_dsp_remote_service_id", "digital_supplier_products", ["remote_service_id"])

    if "digital_supplier_orders" not in tables:
        op.create_table(
            "digital_supplier_orders",
            sa.Column("id", sa.Integer(), primary_key=True),
            sa.Column("order_id", sa.Integer(), sa.ForeignKey("orders.id", ondelete="SET NULL"), nullable=True),
            sa.Column("supplier_id", sa.Integer(), sa.ForeignKey("digital_suppliers.id", ondelete="SET NULL"), nullable=True),
            sa.Column("mapping_id", sa.Integer(), sa.ForeignKey("digital_supplier_products.id", ondelete="SET NULL"), nullable=True),
            sa.Column("goods_id", sa.Integer(), nullable=True),
            sa.Column("user_id", sa.BigInteger(), nullable=False),
            sa.Column("remote_service_id", sa.String(length=128), nullable=False),
            sa.Column("remote_order_id", sa.String(length=128), nullable=True),
            sa.Column("quantity", sa.Integer(), nullable=False, server_default="1"),
            sa.Column("retail_total", sa.Numeric(12, 2), nullable=False, server_default="0.00"),
            sa.Column("supplier_cost", sa.Numeric(12, 4), nullable=False, server_default="0.0000"),
            sa.Column("net_profit", sa.Numeric(12, 4), nullable=False, server_default="0.0000"),
            sa.Column("status", sa.String(length=20), nullable=False, server_default="completed"),
            sa.Column("error_message", sa.Text(), nullable=True),
            sa.Column("notified_waiting", sa.Boolean(), nullable=False, server_default=sa.text("false")),
            sa.Column("created_at", sa.DateTime(timezone=True), nullable=False, server_default=sa.func.now()),
            sa.CheckConstraint("status IN ('completed', 'failed', 'refunded')", name="ck_dso_status"),
        )
        op.create_index("ix_dso_order_id", "digital_supplier_orders", ["order_id"])
        op.create_index("ix_dso_supplier_id", "digital_supplier_orders", ["supplier_id"])
        op.create_index("ix_dso_goods_id", "digital_supplier_orders", ["goods_id"])
        op.create_index("ix_dso_user_id", "digital_supplier_orders", ["user_id"])
        op.create_index("ix_dso_remote_order_id", "digital_supplier_orders", ["remote_order_id"])
        op.create_index("ix_dso_status", "digital_supplier_orders", ["status"])
        op.create_index("ix_dso_created_at", "digital_supplier_orders", ["created_at"])


def downgrade() -> None:
    op.drop_table("digital_supplier_orders")
    op.drop_table("digital_supplier_products")
    op.drop_table("digital_suppliers")
