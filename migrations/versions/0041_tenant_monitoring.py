"""tenants.monitoring: TWG can stop monitoring a company's sites (no NX contact, no alarms), separate from sign-in

Revision ID: 0041
Revises: 0040
Create Date: 2026-12-17
"""
from alembic import op
import sqlalchemy as sa

revision = '0041'
down_revision = '0040'
branch_labels = None
depends_on = None


def upgrade() -> None:
    with op.batch_alter_table('tenants') as b:
        b.add_column(sa.Column('monitoring', sa.Boolean(), nullable=False, server_default=sa.true()))


def downgrade() -> None:
    with op.batch_alter_table('tenants') as b:
        b.drop_column('monitoring')
