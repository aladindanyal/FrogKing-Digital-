"""Phase 6D-2 & 6D-3 Post-Purchase Follow-up and Abandoned Intent Recovery

Revision ID: b8c9d0e1f2a3
Revises: a7b8c9d0e1f2
Create Date: 2026-12-14 14:48:00.000000

"""
from typing import Sequence, Union

from alembic import op
import sqlalchemy as sa


# revision identifiers, used by Alembic.
revision: str = 'b8c9d0e1f2a3'
down_revision: Union[str, None] = 'a7b8c9d0e1f2'
branch_labels: Union[str, Sequence[str], None] = None
depends_on: Union[str, Sequence[str], None] = None


def upgrade() -> None:
    bind = op.get_bind()
    inspector = sa.inspect(bind)
    tables = set(inspector.get_table_names())

    if 'automation_settings' not in tables:
        op.create_table(
            'automation_settings',
            sa.Column('id', sa.Integer(), primary_key=True),
            sa.Column('followup_enabled', sa.Boolean(), nullable=False, server_default=sa.text('false')),
            sa.Column('followup_delay_hours', sa.Integer(), nullable=False, server_default='24'),
            sa.Column('followup_attach_coupon', sa.Boolean(), nullable=False, server_default=sa.text('false')),
            sa.Column('followup_coupon_type', sa.String(length=10), nullable=False, server_default='percent'),
            sa.Column('followup_coupon_value', sa.Numeric(12, 2), nullable=False, server_default='10.00'),
            sa.Column('followup_coupon_expiry_hours', sa.Integer(), nullable=False, server_default='72'),
            sa.Column('abandoned_enabled', sa.Boolean(), nullable=False, server_default=sa.text('false')),
            sa.Column('abandoned_delay_minutes', sa.Integer(), nullable=False, server_default='60'),
            sa.Column('abandoned_cooldown_hours', sa.Integer(), nullable=False, server_default='24'),
            sa.Column('abandoned_attach_coupon', sa.Boolean(), nullable=False, server_default=sa.text('false')),
            sa.Column('abandoned_coupon_type', sa.String(length=10), nullable=False, server_default='percent'),
            sa.Column('abandoned_coupon_value', sa.Numeric(12, 2), nullable=False, server_default='10.00'),
            sa.Column('abandoned_coupon_expiry_hours', sa.Integer(), nullable=False, server_default='24'),
            sa.Column('updated_at', sa.DateTime(timezone=True), nullable=False, server_default=sa.func.now()),
            sa.CheckConstraint("followup_coupon_type IN ('percent', 'fixed')", name='ck_auto_followup_coupon_type'),
            sa.CheckConstraint("abandoned_coupon_type IN ('percent', 'fixed')", name='ck_auto_abandoned_coupon_type'),
        )
        bind.execute(sa.text("INSERT INTO automation_settings (id) VALUES (1)"))

    if 'order_followup_logs' not in tables:
        op.create_table(
            'order_followup_logs',
            sa.Column('id', sa.Integer(), primary_key=True),
            sa.Column('order_id', sa.Integer(), sa.ForeignKey('orders.id', ondelete='CASCADE'), nullable=False, unique=True),
            sa.Column('user_id', sa.BigInteger(), sa.ForeignKey('users.telegram_id', ondelete='SET NULL'), nullable=True),
            sa.Column('status', sa.String(length=20), nullable=False, server_default='sent'),
            sa.Column('promo_code', sa.String(length=50), nullable=True),
            sa.Column('error_message', sa.String(length=255), nullable=True),
            sa.Column('sent_at', sa.DateTime(timezone=True), nullable=False, server_default=sa.func.now()),
            sa.CheckConstraint("status IN ('sent', 'skipped', 'failed')", name='ck_order_followup_status'),
        )
        op.create_index('ix_order_followup_logs_order_id', 'order_followup_logs', ['order_id'], unique=True)
        op.create_index('ix_order_followup_logs_user_id', 'order_followup_logs', ['user_id'], unique=False)

    if 'abandoned_purchase_intents' not in tables:
        op.create_table(
            'abandoned_purchase_intents',
            sa.Column('id', sa.Integer(), primary_key=True),
            sa.Column('user_id', sa.BigInteger(), sa.ForeignKey('users.telegram_id', ondelete='CASCADE'), nullable=False),
            sa.Column('item_id', sa.Integer(), sa.ForeignKey('goods.id', ondelete='CASCADE'), nullable=False),
            sa.Column('quantity', sa.Integer(), nullable=False, server_default='1'),
            sa.Column('status', sa.String(length=20), nullable=False, server_default='open'),
            sa.Column('promo_code', sa.String(length=50), nullable=True),
            sa.Column('error_message', sa.String(length=255), nullable=True),
            sa.Column('created_at', sa.DateTime(timezone=True), nullable=False, server_default=sa.func.now()),
            sa.Column('updated_at', sa.DateTime(timezone=True), nullable=False, server_default=sa.func.now()),
            sa.Column('reminded_at', sa.DateTime(timezone=True), nullable=True),
            sa.CheckConstraint(
                "status IN ('open', 'converted', 'reminded', 'skipped', 'failed')",
                name='ck_abandoned_intent_status',
            ),
        )
        op.create_index('ix_abandoned_purchase_intents_user_id', 'abandoned_purchase_intents', ['user_id'], unique=False)
        op.create_index('ix_abandoned_purchase_intents_item_id', 'abandoned_purchase_intents', ['item_id'], unique=False)
        op.create_index('ix_abandoned_purchase_intents_status', 'abandoned_purchase_intents', ['status'], unique=False)


def downgrade() -> None:
    bind = op.get_bind()
    inspector = sa.inspect(bind)
    tables = set(inspector.get_table_names())

    if 'abandoned_purchase_intents' in tables:
        op.drop_table('abandoned_purchase_intents')
    if 'order_followup_logs' in tables:
        op.drop_table('order_followup_logs')
    if 'automation_settings' in tables:
        op.drop_table('automation_settings')
