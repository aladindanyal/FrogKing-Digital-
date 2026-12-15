"""Hybrid Support System: support_username on store_settings + support_tickets & support_messages tables."""

from alembic import op
import sqlalchemy as sa


revision = "b2c3d4e5f6a8"
down_revision = "a1b2c3d4e5f7"
branch_labels = None
depends_on = None


def upgrade() -> None:
    bind = op.get_bind()
    inspector = sa.inspect(bind)

    ss_cols = {c["name"] for c in inspector.get_columns("store_settings")}
    if "support_username" not in ss_cols:
        op.add_column("store_settings", sa.Column("support_username", sa.String(length=128), nullable=True))

    tables = set(inspector.get_table_names())
    if "support_tickets" not in tables:
        op.create_table(
            "support_tickets",
            sa.Column("id", sa.Integer(), primary_key=True),
            sa.Column("ticket_code", sa.String(length=32), nullable=False, unique=True),
            sa.Column("user_id", sa.BigInteger(), sa.ForeignKey("users.telegram_id", ondelete="CASCADE"), nullable=False),
            sa.Column("order_public_id", sa.String(length=64), nullable=True),
            sa.Column("subject", sa.String(length=255), nullable=False, server_default="Support Request"),
            sa.Column("status", sa.String(length=20), nullable=False, server_default="open"),
            sa.Column("created_at", sa.DateTime(timezone=True), nullable=False, server_default=sa.func.now()),
            sa.Column("updated_at", sa.DateTime(timezone=True), nullable=False, server_default=sa.func.now()),
            sa.Column("last_message_at", sa.DateTime(timezone=True), nullable=False, server_default=sa.func.now()),
            sa.CheckConstraint("status IN ('open', 'answered', 'closed')", name="ck_support_ticket_status"),
        )
        op.create_index("ix_support_tickets_ticket_code", "support_tickets", ["ticket_code"], unique=True)
        op.create_index("ix_support_tickets_user_id", "support_tickets", ["user_id"])
        op.create_index("ix_support_tickets_order_public_id", "support_tickets", ["order_public_id"])
        op.create_index("ix_support_tickets_status", "support_tickets", ["status"])
        op.create_index("ix_support_tickets_last_message_at", "support_tickets", ["last_message_at"])

    if "support_messages" not in tables:
        op.create_table(
            "support_messages",
            sa.Column("id", sa.Integer(), primary_key=True),
            sa.Column("ticket_id", sa.Integer(), sa.ForeignKey("support_tickets.id", ondelete="CASCADE"), nullable=False),
            sa.Column("sender_role", sa.String(length=20), nullable=False),
            sa.Column("sender_telegram_id", sa.BigInteger(), nullable=True),
            sa.Column("body", sa.Text(), nullable=False),
            sa.Column("created_at", sa.DateTime(timezone=True), nullable=False, server_default=sa.func.now()),
            sa.CheckConstraint("sender_role IN ('customer', 'admin')", name="ck_support_message_role"),
        )
        op.create_index("ix_support_messages_ticket_id", "support_messages", ["ticket_id"])


def downgrade() -> None:
    op.drop_table("support_messages")
    op.drop_table("support_tickets")
    op.drop_column("store_settings", "support_username")
