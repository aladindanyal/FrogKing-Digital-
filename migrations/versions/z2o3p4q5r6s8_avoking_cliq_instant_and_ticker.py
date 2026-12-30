"""Add AvoKing CliQ Instant SMS/Email Auto-Verify schema & custom Trust Strip texts.

Revision ID: z2o3p4q5r6s8
Revises: y1n2o3p4q5r7
Create Date: 2026-12-30 22:05:00.000000
"""

import secrets
from typing import Sequence, Union

from alembic import op
import sqlalchemy as sa


revision: str = "z2o3p4q5r6s8"
down_revision: Union[str, None] = "y1n2o3p4q5r7"
branch_labels: Union[str, Sequence[str], None] = None
depends_on: Union[str, Sequence[str], None] = None


def _has_column(insp, table: str, col: str) -> bool:
    if not insp.has_table(table):
        return False
    return any(c["name"] == col for c in insp.get_columns(table))


def _has_index(insp, table: str, idx: str) -> bool:
    if not insp.has_table(table):
        return False
    return any(ix.get("name") == idx for ix in insp.get_indexes(table))


def upgrade() -> None:
    bind = op.get_bind()
    insp = sa.inspect(bind)

    # 1. WebStoreSettings: custom trust ticker texts + CliQ Instant controls
    if insp.has_table("web_store_settings"):
        settings_cols = [
            ("trust_ticker_texts", sa.Column("trust_ticker_texts", sa.Text(), nullable=True)),
            ("cliq_instant_enabled", sa.Column("cliq_instant_enabled", sa.Boolean(), nullable=False, server_default=sa.text("false"))),
            ("cliq_webhook_secret", sa.Column("cliq_webhook_secret", sa.String(length=64), nullable=True)),
            ("cliq_auto_fulfill", sa.Column("cliq_auto_fulfill", sa.Boolean(), nullable=False, server_default=sa.text("true"))),
            ("cliq_unique_fils_enabled", sa.Column("cliq_unique_fils_enabled", sa.Boolean(), nullable=False, server_default=sa.text("true"))),
        ]
        for cname, col in settings_cols:
            if not _has_column(insp, "web_store_settings", cname):
                op.add_column("web_store_settings", col)

        # Ensure an initial random webhook secret exists on row id=1
        try:
            existing_sec = bind.execute(sa.text("SELECT cliq_webhook_secret FROM web_store_settings WHERE id = 1")).scalar()
            if not existing_sec:
                bind.execute(
                    sa.text("UPDATE web_store_settings SET cliq_webhook_secret = :sec WHERE id = 1 AND (cliq_webhook_secret IS NULL OR cliq_webhook_secret = '')"),
                    {"sec": secrets.token_urlsafe(24)},
                )
        except Exception:
            pass

    # 2. WebOrder: unique expected transfer amount + payment reference
    if insp.has_table("web_orders"):
        if not _has_column(insp, "web_orders", "expected_pay_jod"):
            op.add_column("web_orders", sa.Column("expected_pay_jod", sa.Numeric(12, 2), nullable=True))
        if not _has_index(insp, "web_orders", "ix_web_orders_expected_pay_jod"):
            op.create_index("ix_web_orders_expected_pay_jod", "web_orders", ["expected_pay_jod"])
        if not _has_column(insp, "web_orders", "payment_reference"):
            op.add_column("web_orders", sa.Column("payment_reference", sa.String(length=120), nullable=True))
        if not _has_index(insp, "web_orders", "ix_web_orders_payment_reference"):
            op.create_index("ix_web_orders_payment_reference", "web_orders", ["payment_reference"])

    # 3. WebIncomingPayment log table
    if not insp.has_table("web_incoming_payments"):
        op.create_table(
            "web_incoming_payments",
            sa.Column("id", sa.Integer(), primary_key=True),
            sa.Column("source_provider", sa.String(length=32), nullable=False, server_default="sms"),
            sa.Column("sender", sa.String(length=120), nullable=True),
            sa.Column("raw_text", sa.Text(), nullable=False),
            sa.Column("parsed_amount_jod", sa.Numeric(12, 2), nullable=True, index=True),
            sa.Column("parsed_reference", sa.String(length=120), nullable=True, index=True),
            sa.Column("parsed_sender_name", sa.String(length=120), nullable=True),
            sa.Column("matched_order_id", sa.Integer(), sa.ForeignKey("web_orders.id", ondelete="SET NULL"), nullable=True, index=True),
            sa.Column("status", sa.String(length=24), nullable=False, server_default="unmatched", index=True),
            sa.Column("created_at", sa.DateTime(timezone=True), nullable=False, server_default=sa.func.now(), index=True),
            sa.CheckConstraint("status IN ('matched', 'unmatched', 'duplicate', 'ignored')", name="ck_wip_status"),
        )


def downgrade() -> None:
    bind = op.get_bind()
    insp = sa.inspect(bind)
    if insp.has_table("web_incoming_payments"):
        op.drop_table("web_incoming_payments")
    for cname in ("payment_reference", "expected_pay_jod"):
        if _has_column(insp, "web_orders", cname):
            op.drop_column("web_orders", cname)
    for cname in (
        "cliq_unique_fils_enabled",
        "cliq_auto_fulfill",
        "cliq_webhook_secret",
        "cliq_instant_enabled",
        "trust_ticker_texts",
    ):
        if _has_column(insp, "web_store_settings", cname):
            op.drop_column("web_store_settings", cname)
