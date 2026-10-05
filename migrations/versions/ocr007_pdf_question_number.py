"""Add pdf_question_number to extracted_questions.

Revision ID: ocr007_pdf_question_number
Revises: ocr006_agentic
Create Date: 2026-03-27
"""
from alembic import op
import sqlalchemy as sa

revision = "ocr007_pdf_question_number"
down_revision = "ocr006_agentic"
branch_labels = None
depends_on = None


def upgrade() -> None:
    op.add_column(
        "extracted_questions",
        sa.Column("pdf_question_number", sa.Integer(), nullable=True),
    )


def downgrade() -> None:
    op.drop_column("extracted_questions", "pdf_question_number")
