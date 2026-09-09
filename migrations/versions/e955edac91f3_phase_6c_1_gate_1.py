"""Phase 6C.1 Gate 1

Revision ID: e955edac91f3
Revises: c7d8e9f0a1b2
Create Date: 2026-09-03 14:29:45.468716

"""
from typing import Sequence, Union

from alembic import op
import sqlalchemy as sa


# revision identifiers, used by Alembic.
revision: str = 'e955edac91f3'
down_revision: Union[str, None] = 'c7d8e9f0a1b2'
branch_labels: Union[str, Sequence[str], None] = None
depends_on: Union[str, Sequence[str], None] = None


def upgrade() -> None:
    bind = op.get_bind()
    inspector = sa.inspect(bind)

    # --- 1. StoreSettings: restock_notification_mode ---
    ss_cols = {col['name']: col for col in inspector.get_columns('store_settings')}
    if 'restock_notification_mode' not in ss_cols:
        op.add_column(
            'store_settings',
            sa.Column('restock_notification_mode', sa.String(length=20), server_default='manual', nullable=True)
        )

    # Drop existing check constraint BEFORE data normalization or type/default repair
    ss_constraints = {c.get('name') for c in inspector.get_check_constraints('store_settings') if c.get('name')}
    if 'ck_store_settings_restock_mode' in ss_constraints:
        op.drop_constraint('ck_store_settings_restock_mode', 'store_settings', type_='check')

    # Normalize data
    op.execute(
        "UPDATE store_settings SET restock_notification_mode = 'manual' "
        "WHERE restock_notification_mode IS NULL OR restock_notification_mode NOT IN ('off', 'manual', 'automatic')"
    )

    # Alter column narrowing types and defaults safely
    op.alter_column(
        'store_settings',
        'restock_notification_mode',
        existing_type=sa.String(length=20),
        type_=sa.String(length=20),
        nullable=False,
        server_default='manual'
    )

    # Recreate authoritative check constraint normally (validated)
    op.create_check_constraint(
        'ck_store_settings_restock_mode',
        'store_settings',
        "restock_notification_mode IN ('off', 'manual', 'automatic')"
    )

    # --- 2. Goods: restock_notification_mode ---
    goods_cols = {col['name']: col for col in inspector.get_columns('goods')}
    if 'restock_notification_mode' not in goods_cols:
        op.add_column(
            'goods',
            sa.Column('restock_notification_mode', sa.String(length=20), nullable=True)
        )

    # Drop existing check constraint BEFORE data normalization or type/default repair
    goods_constraints = {c.get('name') for c in inspector.get_check_constraints('goods') if c.get('name')}
    if 'ck_goods_restock_mode' in goods_constraints:
        op.drop_constraint('ck_goods_restock_mode', 'goods', type_='check')

    # Normalize invalid Goods values to SQL NULL
    op.execute(
        "UPDATE goods SET restock_notification_mode = NULL "
        "WHERE restock_notification_mode IS NOT NULL AND restock_notification_mode NOT IN ('off', 'manual', 'automatic')"
    )

    # Alter column definition: nullable, VARCHAR(20), and explicitly remove any drifted server default
    op.alter_column(
        'goods',
        'restock_notification_mode',
        existing_type=sa.String(length=20),
        type_=sa.String(length=20),
        nullable=True,
        server_default=None
    )

    # Recreate authoritative check constraint normally (validated)
    op.create_check_constraint(
        'ck_goods_restock_mode',
        'goods',
        "restock_notification_mode IN ('off', 'manual', 'automatic')"
    )

    # --- 3. ProductRestockSubscription: notification_pending and index ---
    sub_cols = {col['name']: col for col in inspector.get_columns('product_restock_subscriptions')}
    if 'notification_pending' not in sub_cols:
        op.add_column(
            'product_restock_subscriptions',
            sa.Column('notification_pending', sa.Boolean(), server_default=sa.text('false'), nullable=True)
        )

    # Normalize values
    op.execute(
        "UPDATE product_restock_subscriptions SET notification_pending = false "
        "WHERE notification_pending IS NULL OR notification_pending = true"
    )

    op.alter_column(
        'product_restock_subscriptions',
        'notification_pending',
        existing_type=sa.Boolean(),
        type_=sa.Boolean(),
        nullable=False,
        server_default=sa.text('false')
    )

    # Deterministic index convergence
    sub_indexes = {idx.get('name') for idx in inspector.get_indexes('product_restock_subscriptions') if idx.get('name')}
    if 'ix_restock_sub_pending' in sub_indexes:
        op.drop_index('ix_restock_sub_pending', table_name='product_restock_subscriptions')
    if 'ix_restock_sub_status_pending' in sub_indexes:
        op.drop_index('ix_restock_sub_status_pending', table_name='product_restock_subscriptions')

    op.create_index(
        'ix_restock_sub_status_pending',
        'product_restock_subscriptions',
        ['status', 'notification_pending'],
        unique=False
    )


def downgrade() -> None:
    bind = op.get_bind()
    inspector = sa.inspect(bind)
    tables = set(inspector.get_table_names())

    if 'product_restock_subscriptions' in tables:
        sub_indexes = {idx.get('name') for idx in inspector.get_indexes('product_restock_subscriptions') if idx.get('name')}
        if 'ix_restock_sub_status_pending' in sub_indexes:
            op.drop_index('ix_restock_sub_status_pending', table_name='product_restock_subscriptions')
        if 'ix_restock_sub_pending' in sub_indexes:
            op.drop_index('ix_restock_sub_pending', table_name='product_restock_subscriptions')

        sub_cols = {col['name'] for col in inspector.get_columns('product_restock_subscriptions')}
        if 'notification_pending' in sub_cols:
            op.drop_column('product_restock_subscriptions', 'notification_pending')

    if 'goods' in tables:
        goods_constraints = {c.get('name') for c in inspector.get_check_constraints('goods') if c.get('name')}
        if 'ck_goods_restock_mode' in goods_constraints:
            op.drop_constraint('ck_goods_restock_mode', 'goods', type_='check')

        goods_cols = {col['name'] for col in inspector.get_columns('goods')}
        if 'restock_notification_mode' in goods_cols:
            op.drop_column('goods', 'restock_notification_mode')

    if 'store_settings' in tables:
        ss_constraints = {c.get('name') for c in inspector.get_check_constraints('store_settings') if c.get('name')}
        if 'ck_store_settings_restock_mode' in ss_constraints:
            op.drop_constraint('ck_store_settings_restock_mode', 'store_settings', type_='check')

        ss_cols = {col['name'] for col in inspector.get_columns('store_settings')}
        if 'restock_notification_mode' in ss_cols:
            op.drop_column('store_settings', 'restock_notification_mode')
