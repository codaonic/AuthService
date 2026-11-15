"""two-step sign-in for people and admins; refresh tokens checkable without Redis

Revision ID: c6d7e8f9a0b1
Revises: b5c6d7e8f9a0
Create Date: 2026-11-14 00:00:00.000000
"""
from typing import Sequence, Union

import sqlalchemy as sa
from alembic import op


revision: str = "c6d7e8f9a0b1"
down_revision: Union[str, Sequence[str], None] = "b5c6d7e8f9a0"
branch_labels: Union[str, Sequence[str], None] = None
depends_on: Union[str, Sequence[str], None] = None


def upgrade() -> None:
    op.add_column("users", sa.Column("mfa_recovery_codes", sa.JSON(), nullable=True))
    op.add_column("admin_users", sa.Column("mfa_secret", sa.String(), nullable=True))
    op.add_column("admin_users", sa.Column("mfa_recovery_codes", sa.JSON(), nullable=True))
    op.add_column("refresh_tokens", sa.Column("auth_time", sa.Integer(), nullable=True))
    op.add_column("refresh_tokens", sa.Column("sid", sa.String(), nullable=True))


def downgrade() -> None:
    op.drop_column("refresh_tokens", "sid")
    op.drop_column("refresh_tokens", "auth_time")
    op.drop_column("admin_users", "mfa_recovery_codes")
    op.drop_column("admin_users", "mfa_secret")
    op.drop_column("users", "mfa_recovery_codes")
