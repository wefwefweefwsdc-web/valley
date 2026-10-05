"""referral campaigns: mock date and the frozen podium

Revision ID: ref002
Revises: mockx001
Create Date: 2026-09-30

Additive only: both columns are nullable, so the running bot (which doesn't know them)
keeps working until it is redeployed.

"""

from collections.abc import Sequence

import sqlalchemy as sa
from alembic import op

revision: str = "ref002"
down_revision: str | None = "mockx001"
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None


def upgrade() -> None:
    op.add_column("referral_campaigns", sa.Column("mock_date", sa.Date(), nullable=True))
    op.add_column("referral_campaigns", sa.Column("podium", sa.JSON(), nullable=True))


def downgrade() -> None:
    op.drop_column("referral_campaigns", "podium")
    op.drop_column("referral_campaigns", "mock_date")
