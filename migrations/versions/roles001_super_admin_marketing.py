"""super_admin and marketing roles

Revision ID: roles001
Revises: ref001
Create Date: 2026-09-25

"""

from collections.abc import Sequence

from alembic import op

revision: str = "roles001"
down_revision: str | None = "ref001"
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None


def upgrade() -> None:
    # SQLite stores the role as plain text; only the Postgres enum type needs the new names
    if op.get_context().dialect.name != "postgresql":
        return
    # ALTER TYPE ... ADD VALUE can't run inside a transaction block on older Postgres
    with op.get_context().autocommit_block():
        op.execute("ALTER TYPE userrole ADD VALUE IF NOT EXISTS 'SUPER_ADMIN'")
        op.execute("ALTER TYPE userrole ADD VALUE IF NOT EXISTS 'MARKETING'")


def downgrade() -> None:
    # Postgres can't drop a value from an enum type. The two names stay and are harmless
    # once no user has them.
    pass
