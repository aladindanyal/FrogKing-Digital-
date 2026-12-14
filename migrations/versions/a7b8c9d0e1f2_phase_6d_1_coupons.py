"""Phase 6D-1 Comprehensive Coupons (Private, Public Listed, Main Menu Button)

Revision ID: a7b8c9d0e1f2
Revises: f1a2b3c4d5e6
Create Date: 2026-12-14 14:12:00.000000

"""
from typing import Sequence, Union

from alembic import op
import sqlalchemy as sa


# revision identifiers, used by Alembic.
revision: str = 'a7b8c9d0e1f2'
down_revision: Union[str, None] = 'f1a2b3c4d5e6'
branch_labels: Union[str, Sequence[str], None] = None
depends_on: Union[str, Sequence[str], None] = None


def upgrade() -> None:
    bind = op.get_bind()
    inspector = sa.inspect(bind)
    tables = set(inspector.get_table_names())

    if 'promo_codes' in tables:
        cols = {col['name'] for col in inspector.get_columns('promo_codes')}
        if bind.dialect.name == 'sqlite':
            with op.batch_alter_table('promo_codes') as batch_op:
                if 'target_user_id' not in cols:
                    batch_op.add_column(sa.Column('target_user_id', sa.BigInteger(), nullable=True))
                if 'is_public_listed' not in cols:
                    batch_op.add_column(
                        sa.Column('is_public_listed', sa.Boolean(), nullable=False, server_default=sa.text('0'))
                    )
                if 'description' not in cols:
                    batch_op.add_column(sa.Column('description', sa.String(length=255), nullable=True))
        else:
            if 'target_user_id' not in cols:
                op.add_column('promo_codes', sa.Column('target_user_id', sa.BigInteger(), nullable=True))
                fks = {fk.get('name') for fk in inspector.get_foreign_keys('promo_codes') if fk.get('name')}
                if 'fk_promo_codes_target_user_id' not in fks:
                    op.create_foreign_key(
                        'fk_promo_codes_target_user_id',
                        'promo_codes',
                        'users',
                        ['target_user_id'],
                        ['telegram_id'],
                        ondelete='SET NULL',
                    )
            if 'is_public_listed' not in cols:
                op.add_column(
                    'promo_codes',
                    sa.Column('is_public_listed', sa.Boolean(), nullable=False, server_default=sa.text('false')),
                )
            if 'description' not in cols:
                op.add_column('promo_codes', sa.Column('description', sa.String(length=255), nullable=True))

        indexes = {idx.get('name') for idx in inspector.get_indexes('promo_codes') if idx.get('name')}
        if 'ix_promo_codes_target_user_id' not in indexes:
            op.create_index('ix_promo_codes_target_user_id', 'promo_codes', ['target_user_id'], unique=False)
        if 'ix_promo_codes_is_public_listed' not in indexes:
            op.create_index('ix_promo_codes_is_public_listed', 'promo_codes', ['is_public_listed'], unique=False)

    # Seed main menu "coupons" button if table exists and button is not present
    if 'main_menu_button_settings' in tables:
        existing = bind.execute(
            sa.text("SELECT id FROM main_menu_button_settings WHERE action_key = 'coupons'")
        ).fetchone()
        if existing is None:
            bind.execute(
                sa.text(
                    "INSERT INTO main_menu_button_settings "
                    "(action_key, label_en, label_ar, label_ru, label_zh, label_vi, label_tr, label_es, "
                    "is_enabled, row_order, column_order, owner_only) "
                    "VALUES (:ak, :en, :ar, :ru, :zh, :vi, :tr, :es, :enabled, :ro, :co, :owner_only)"
                ),
                {
                    "ak": "coupons",
                    "en": "🎟️ Coupons",
                    "ar": "🎟️ الكوبونات",
                    "ru": "🎟️ Купоны",
                    "zh": "🎟️ 优惠券",
                    "vi": "🎟️ Mã giảm giá",
                    "tr": "🎟️ Kuponlar",
                    "es": "🎟️ Cupones",
                    "enabled": True,
                    "ro": 4,
                    "co": 0,
                    "owner_only": False,
                },
            )


def downgrade() -> None:
    bind = op.get_bind()
    inspector = sa.inspect(bind)
    tables = set(inspector.get_table_names())

    if 'main_menu_button_settings' in tables:
        bind.execute(sa.text("DELETE FROM main_menu_button_settings WHERE action_key = 'coupons'"))

    if 'promo_codes' in tables:
        indexes = {idx.get('name') for idx in inspector.get_indexes('promo_codes') if idx.get('name')}
        if 'ix_promo_codes_is_public_listed' in indexes:
            op.drop_index('ix_promo_codes_is_public_listed', table_name='promo_codes')
        if 'ix_promo_codes_target_user_id' in indexes:
            op.drop_index('ix_promo_codes_target_user_id', table_name='promo_codes')

        cols = {col['name'] for col in inspector.get_columns('promo_codes')}
        if bind.dialect.name == 'sqlite':
            with op.batch_alter_table('promo_codes') as batch_op:
                if 'description' in cols:
                    batch_op.drop_column('description')
                if 'is_public_listed' in cols:
                    batch_op.drop_column('is_public_listed')
                if 'target_user_id' in cols:
                    batch_op.drop_column('target_user_id')
        else:
            fks = {fk.get('name') for fk in inspector.get_foreign_keys('promo_codes') if fk.get('name')}
            if 'fk_promo_codes_target_user_id' in fks:
                op.drop_constraint('fk_promo_codes_target_user_id', 'promo_codes', type_='foreignkey')
            if 'description' in cols:
                op.drop_column('promo_codes', 'description')
            if 'is_public_listed' in cols:
                op.drop_column('promo_codes', 'is_public_listed')
            if 'target_user_id' in cols:
                op.drop_column('promo_codes', 'target_user_id')
