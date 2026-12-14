"""Phase 7A Payment Core (PaymentProviderSettings + PaymentIntent)

Revision ID: c9d0e1f2a3b4
Revises: b8c9d0e1f2a3
Create Date: 2026-12-14 16:00:00.000000

"""
from typing import Sequence, Union

from alembic import op
import sqlalchemy as sa


revision: str = 'c9d0e1f2a3b4'
down_revision: Union[str, None] = 'b8c9d0e1f2a3'
branch_labels: Union[str, Sequence[str], None] = None
depends_on: Union[str, Sequence[str], None] = None


DEFAULT_PROVIDERS = [
    ("usdt_bep20", "💎 USDT BEP20 (BSC)", "0.10", "10000.00", 30, 3),
    ("usdt_trc20", "🔴 USDT TRC20 (TRON)", "1.00", "10000.00", 30, 3),
    ("binance_pay", "🟡 Binance Pay (UID)", "0.10", "5000.00", 20, 0),
    ("bybit_uid", "⚫ Bybit Internal (UID)", "0.10", "5000.00", 20, 0),
]


def upgrade() -> None:
    bind = op.get_bind()
    inspector = sa.inspect(bind)
    tables = set(inspector.get_table_names())

    if 'payment_provider_settings' not in tables:
        op.create_table(
            'payment_provider_settings',
            sa.Column('id', sa.Integer(), primary_key=True),
            sa.Column('provider_key', sa.String(length=32), nullable=False, unique=True),
            sa.Column('display_name', sa.String(length=64), nullable=False),
            sa.Column('is_enabled', sa.Boolean(), nullable=False, server_default=sa.text('false')),
            sa.Column('destination', sa.String(length=160), nullable=True),
            sa.Column('min_amount', sa.Numeric(12, 2), nullable=False, server_default='0.10'),
            sa.Column('max_amount', sa.Numeric(12, 2), nullable=False, server_default='10000.00'),
            sa.Column('expiry_minutes', sa.Integer(), nullable=False, server_default='30'),
            sa.Column('required_confirmations', sa.Integer(), nullable=False, server_default='3'),
            sa.Column('instructions', sa.Text(), nullable=True),
            sa.Column('updated_at', sa.DateTime(timezone=True), nullable=False, server_default=sa.func.now()),
            sa.CheckConstraint('min_amount >= 0', name='ck_pay_provider_min_pos'),
            sa.CheckConstraint('max_amount >= min_amount', name='ck_pay_provider_max_ge_min'),
            sa.CheckConstraint('expiry_minutes >= 5', name='ck_pay_provider_expiry_min'),
            sa.CheckConstraint('required_confirmations >= 0', name='ck_pay_provider_conf_pos'),
        )
        op.create_index('ix_payment_provider_settings_provider_key', 'payment_provider_settings', ['provider_key'], unique=True)

        for key, name, mn, mx, exp, conf in DEFAULT_PROVIDERS:
            bind.execute(
                sa.text(
                    "INSERT INTO payment_provider_settings "
                    "(provider_key, display_name, is_enabled, min_amount, max_amount, expiry_minutes, required_confirmations) "
                    "VALUES (:k, :n, :en, :mn, :mx, :exp, :conf)"
                ),
                {"k": key, "n": name, "en": False, "mn": mn, "mx": mx, "exp": exp, "conf": conf},
            )

    if 'payment_intents' not in tables:
        op.create_table(
            'payment_intents',
            sa.Column('id', sa.Integer(), primary_key=True),
            sa.Column('public_id', sa.String(length=32), nullable=False, unique=True),
            sa.Column('user_id', sa.BigInteger(), sa.ForeignKey('users.telegram_id', ondelete='CASCADE'), nullable=False),
            sa.Column('provider_key', sa.String(length=32), nullable=False),
            sa.Column('purpose', sa.String(length=20), nullable=False, server_default='direct_order'),
            sa.Column('status', sa.String(length=24), nullable=False, server_default='awaiting_tx'),
            sa.Column('expected_amount', sa.Numeric(12, 4), nullable=False),
            sa.Column('received_amount', sa.Numeric(12, 4), nullable=True),
            sa.Column('currency', sa.String(length=16), nullable=False, server_default='USDT'),
            sa.Column('destination', sa.String(length=160), nullable=False),
            sa.Column('tx_reference', sa.String(length=160), nullable=True),
            sa.Column('item_id', sa.Integer(), sa.ForeignKey('goods.id', ondelete='SET NULL'), nullable=True),
            sa.Column('item_name_snapshot', sa.String(length=100), nullable=True),
            sa.Column('quantity', sa.Integer(), nullable=False, server_default='1'),
            sa.Column('promo_code', sa.String(length=50), nullable=True),
            sa.Column('fulfilled_order_id', sa.Integer(), sa.ForeignKey('orders.id', ondelete='SET NULL'), nullable=True),
            sa.Column('error_message', sa.String(length=255), nullable=True),
            sa.Column('expires_at', sa.DateTime(timezone=True), nullable=False),
            sa.Column('verified_at', sa.DateTime(timezone=True), nullable=True),
            sa.Column('created_at', sa.DateTime(timezone=True), nullable=False, server_default=sa.func.now()),
            sa.Column('updated_at', sa.DateTime(timezone=True), nullable=False, server_default=sa.func.now()),
            sa.UniqueConstraint('provider_key', 'tx_reference', name='uq_payment_intent_provider_tx'),
            sa.CheckConstraint("purpose IN ('direct_order', 'wallet_topup')", name='ck_payment_intent_purpose'),
            sa.CheckConstraint(
                "status IN ('awaiting_tx', 'verifying', 'paid', 'fulfilled', 'credited_wallet', 'expired', 'cancelled', 'failed')",
                name='ck_payment_intent_status',
            ),
            sa.CheckConstraint('expected_amount > 0', name='ck_payment_intent_expected_pos'),
        )
        op.create_index('ix_payment_intents_public_id', 'payment_intents', ['public_id'], unique=True)
        op.create_index('ix_payment_intents_user_id', 'payment_intents', ['user_id'], unique=False)
        op.create_index('ix_payment_intents_provider_key', 'payment_intents', ['provider_key'], unique=False)
        op.create_index('ix_payment_intents_status', 'payment_intents', ['status'], unique=False)


def downgrade() -> None:
    bind = op.get_bind()
    inspector = sa.inspect(bind)
    tables = set(inspector.get_table_names())

    if 'payment_intents' in tables:
        op.drop_table('payment_intents')
    if 'payment_provider_settings' in tables:
        op.drop_table('payment_provider_settings')
