"""let an application shorten its own access-token and refresh-token lifetimes

Revision ID: f9a0b1c2d3e4
Revises: e8f9a0b1c2d3
Create Date: 2026-12-03 00:00:00.000000
"""
from typing import Sequence, Union

import sqlalchemy as sa
from alembic import op


revision: str = "f9a0b1c2d3e4"
down_revision: Union[str, Sequence[str], None] = "e8f9a0b1c2d3"
branch_labels: Union[str, Sequence[str], None] = None
depends_on: Union[str, Sequence[str], None] = None


def upgrade() -> None:
    # 0 = the deployment-wide lifetime, which is what every app has today.
    op.add_column("clients", sa.Column("access_token_ttl_seconds", sa.Integer(), nullable=False, server_default="0"))
    op.add_column("clients", sa.Column("refresh_token_ttl_seconds", sa.Integer(), nullable=False, server_default="0"))


def downgrade() -> None:
    op.drop_column("clients", "refresh_token_ttl_seconds")
    op.drop_column("clients", "access_token_ttl_seconds")
