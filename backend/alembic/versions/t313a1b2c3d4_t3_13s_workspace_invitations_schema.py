"""t3.13s workspace invitations schema

Revision ID: t313a1b2c3d4
Revises: t312a1b2c3d4
Create Date: 2026-12-16 16:26:00.000000

T3.13-S (schema only): workspace_invitations table for existing-account
team invitations.
"""
from typing import Sequence, Union

from alembic import op
import sqlalchemy as sa
from sqlalchemy.dialects import postgresql

# revision identifiers, used by Alembic.
revision: str = 't313a1b2c3d4'
down_revision: Union[str, None] = 't312a1b2c3d4'
branch_labels: Union[str, Sequence[str], None] = None
depends_on: Union[str, Sequence[str], None] = None


def upgrade() -> None:
    op.create_table(
        'workspace_invitations',
        sa.Column('workspace_id', postgresql.UUID(as_uuid=True), nullable=False),
        sa.Column('email', sa.Text(), nullable=False),
        sa.Column('role', sa.String(length=20), nullable=False),
        sa.Column('token_hash', sa.String(length=64), nullable=False),
        sa.Column('invited_by', postgresql.UUID(as_uuid=True), nullable=True),
        sa.Column('expires_at', sa.DateTime(timezone=True), nullable=False),
        sa.Column('accepted_at', sa.DateTime(timezone=True), nullable=True),
        sa.Column('accepted_by', postgresql.UUID(as_uuid=True), nullable=True),
        sa.Column('revoked_at', sa.DateTime(timezone=True), nullable=True),
        sa.Column('revoked_by', postgresql.UUID(as_uuid=True), nullable=True),
        sa.Column('id', postgresql.UUID(as_uuid=True), nullable=False),
        sa.Column('created_at', sa.DateTime(timezone=True), server_default=sa.text('now()'), nullable=False),
        sa.Column('updated_at', sa.DateTime(timezone=True), server_default=sa.text('now()'), nullable=False),
        sa.CheckConstraint("email = lower(btrim(email)) AND email <> ''", name='ck_workspace_invitations_email_normalized'),
        sa.CheckConstraint("role IN ('accountant', 'staff', 'auditor')", name='ck_workspace_invitations_role'),
        sa.CheckConstraint('char_length(token_hash) = 64', name='ck_workspace_invitations_token_hash_len'),
        sa.CheckConstraint('NOT (accepted_at IS NOT NULL AND revoked_at IS NOT NULL)', name='ck_workspace_invitations_terminal_state'),
        sa.ForeignKeyConstraint(['accepted_by'], ['users.id'], ondelete='SET NULL'),
        sa.ForeignKeyConstraint(['invited_by'], ['users.id'], ondelete='SET NULL'),
        sa.ForeignKeyConstraint(['revoked_by'], ['users.id'], ondelete='SET NULL'),
        sa.ForeignKeyConstraint(['workspace_id'], ['workspaces.id'], ondelete='CASCADE'),
        sa.PrimaryKeyConstraint('id'),
        sa.UniqueConstraint('token_hash', name='uq_workspace_invitations_token_hash'),
    )
    op.create_index(
        'ix_workspace_invitations_ws_created',
        'workspace_invitations',
        ['workspace_id', 'created_at'],
        unique=False,
    )
    op.create_index(
        'uq_workspace_invitations_pending_ws_email',
        'workspace_invitations',
        ['workspace_id', 'email'],
        unique=True,
        postgresql_where=sa.text('accepted_at IS NULL AND revoked_at IS NULL'),
    )


def downgrade() -> None:
    op.drop_index('uq_workspace_invitations_pending_ws_email', table_name='workspace_invitations')
    op.drop_index('ix_workspace_invitations_ws_created', table_name='workspace_invitations')
    op.drop_table('workspace_invitations')
