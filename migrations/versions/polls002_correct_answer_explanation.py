"""polls002: add correct_answer and explanation to poll_questions

Revision ID: polls002
Revises: polls001
Create Date: 2026-05-27
"""
from alembic import op
import sqlalchemy as sa

revision = 'polls002'
down_revision = 'polls001'
branch_labels = None
depends_on = None


def upgrade() -> None:
    op.add_column('poll_questions', sa.Column('correct_answer', sa.String(10), nullable=True))
    op.add_column('poll_questions', sa.Column('explanation', sa.Text(), nullable=True))


def downgrade() -> None:
    op.drop_column('poll_questions', 'explanation')
    op.drop_column('poll_questions', 'correct_answer')
