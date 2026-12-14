"""Phase 6C.1 Restock Announcement Link on BroadcastCampaign

Revision ID: f1a2b3c4d5e6
Revises: e955edac91f3
Create Date: 2026-12-13 17:35:00.000000

"""
from typing import Sequence, Union

from alembic import op
import sqlalchemy as sa


# revision identifiers, used by Alembic.
revision: str = 'f1a2b3c4d5e6'
down_revision: Union[str, None] = 'e955edac91f3'
branch_labels: Union[str, Sequence[str], None] = None
depends_on: Union[str, Sequence[str], None] = None


def upgrade() -> None:
    bind = op.get_bind()
    inspector = sa.inspect(bind)
    tables = set(inspector.get_table_names())
    if 'broadcast_campaigns' not in tables:
        return

    cols = {col['name'] for col in inspector.get_columns('broadcast_campaigns')}
    if 'restock_item_id' not in cols:
        if bind.dialect.name == 'sqlite':
            with op.batch_alter_table('broadcast_campaigns') as batch_op:
                batch_op.add_column(sa.Column('restock_item_id', sa.Integer(), nullable=True))
        else:
            op.add_column(
                'broadcast_campaigns',
                sa.Column('restock_item_id', sa.Integer(), nullable=True),
            )
            fks = {fk.get('name') for fk in inspector.get_foreign_keys('broadcast_campaigns') if fk.get('name')}
            if 'fk_broadcast_campaigns_restock_item_id' not in fks:
                op.create_foreign_key(
                    'fk_broadcast_campaigns_restock_item_id',
                    'broadcast_campaigns',
                    'goods',
                    ['restock_item_id'],
                    ['id'],
                    ondelete='SET NULL',
                )


def downgrade() -> None:
    bind = op.get_bind()
    inspector = sa.inspect(bind)
    tables = set(inspector.get_table_names())
    if 'broadcast_campaigns' not in tables:
        return

    cols = {col['name'] for col in inspector.get_columns('broadcast_campaigns')}
    if 'restock_item_id' in cols:
        if bind.dialect.name == 'sqlite':
            with op.batch_alter_table('broadcast_campaigns') as batch_op:
                batch_op.drop_column('restock_item_id')
        else:
            fks = {fk.get('name') for fk in inspector.get_foreign_keys('broadcast_campaigns') if fk.get('name')}
            if 'fk_broadcast_campaigns_restock_item_id' in fks:
                op.drop_constraint(
                    'fk_broadcast_campaigns_restock_item_id',
                    'broadcast_campaigns',
                    type_='foreignkey',
                )
            op.drop_column('broadcast_campaigns', 'restock_item_id')
