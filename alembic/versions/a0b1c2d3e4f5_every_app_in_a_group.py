"""put every admin-added application in a group

Revision ID: a0b1c2d3e4f5
Revises: f9a0b1c2d3e4
Create Date: 2026-12-12

Applications now always belong to a group. Each one added by an admin
without a group gets a new group of its own, named after it. A group with
one application holds exactly that application's users, so nobody's
sign-in changes. Self-registered clients (/register, CIMD) are left as
they are: they identify themselves and are not managed per group.
"""

import uuid
from typing import Sequence, Union

import sqlalchemy as sa
from alembic import op

revision: str = "a0b1c2d3e4f5"
down_revision: Union[str, Sequence[str], None] = "f9a0b1c2d3e4"
branch_labels: Union[str, Sequence[str], None] = None
depends_on: Union[str, Sequence[str], None] = None


def upgrade() -> None:
    conn = op.get_bind()
    taken = {name for (name,) in conn.execute(sa.text("SELECT name FROM user_pools"))}
    apps = conn.execute(
        sa.text(
            "SELECT id, client_id, client_name FROM clients "
            "WHERE user_pool_id IS NULL AND registration_method = 'static' ORDER BY created_at"
        )
    ).all()
    for app_id, client_id, client_name in apps:
        base = (client_name or client_id).strip() or client_id
        name, n = base, 2
        while name in taken:
            name, n = f"{base} ({n})", n + 1
        taken.add(name)
        pool_id = uuid.uuid4()
        conn.execute(
            sa.text("INSERT INTO user_pools (id, name, restrict_new_apps) VALUES (:id, :name, false)"),
            {"id": pool_id if conn.dialect.name == "postgresql" else pool_id.hex, "name": name},
        )
        conn.execute(
            sa.text("UPDATE clients SET user_pool_id = :pool WHERE id = :app"),
            {"pool": pool_id if conn.dialect.name == "postgresql" else pool_id.hex, "app": app_id},
        )


def downgrade() -> None:
    # The groups made here are ordinary groups by now; nothing to undo safely.
    pass
