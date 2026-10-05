"""Add mock test fields to tests table

Revision ID: mock001
Revises: vocab001
Create Date: 2026-05-04

"""
from typing import Sequence, Union

from alembic import op
import sqlalchemy as sa

revision: str = "mock001"
down_revision: Union[str, None] = "vocab001"
branch_labels: Union[str, Sequence[str], None] = None
depends_on: Union[str, Sequence[str], None] = None


def upgrade() -> None:
    op.add_column("tests", sa.Column("is_mock", sa.Boolean(), nullable=False, server_default="false"))
    op.add_column("tests", sa.Column("mock_code", sa.String(20), nullable=True))
    op.add_column("tests", sa.Column("mock_status", sa.String(20), nullable=True))
    op.create_unique_constraint("uq_tests_mock_code", "tests", ["mock_code"])
    op.create_index("ix_tests_mock_code", "tests", ["mock_code"])


def downgrade() -> None:
    op.drop_index("ix_tests_mock_code", "tests")
    op.drop_constraint("uq_tests_mock_code", "tests", type_="unique")
    op.drop_column("tests", "mock_status")
    op.drop_column("tests", "mock_code")
    op.drop_column("tests", "is_mock")
