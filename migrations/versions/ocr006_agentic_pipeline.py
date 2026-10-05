"""Add agentic pipeline columns and enums.

Revision ID: ocr006_agentic
Revises: ocr005_pdf_data
Create Date: 2026-03-23
"""
from alembic import op
import sqlalchemy as sa

revision = "ocr006_agentic"
down_revision = "ocr005_pdf_data"
branch_labels = None
depends_on = None


def upgrade() -> None:
    # Add new enum values
    op.execute("ALTER TYPE ocrprovider ADD VALUE IF NOT EXISTS 'google'")
    op.execute("ALTER TYPE ocrjobstatus ADD VALUE IF NOT EXISTS 'analyzing'")
    op.execute("ALTER TYPE ocrjobstatus ADD VALUE IF NOT EXISTS 'extracting'")
    op.execute("ALTER TYPE ocrjobstatus ADD VALUE IF NOT EXISTS 'validating'")

    # OCRJob: add page_map
    op.add_column("ocr_jobs", sa.Column("page_map", sa.JSON(), nullable=True))

    # ExtractedQuestion: add figure storage
    op.add_column("extracted_questions", sa.Column("cropped_figure_data", sa.LargeBinary(), nullable=True))
    op.add_column("extracted_questions", sa.Column("figure_bbox", sa.JSON(), nullable=True))

    # Question: add video explanation URL
    op.add_column("questions", sa.Column("explanation_video_url", sa.String(500), nullable=True))


def downgrade() -> None:
    op.drop_column("questions", "explanation_video_url")
    op.drop_column("extracted_questions", "figure_bbox")
    op.drop_column("extracted_questions", "cropped_figure_data")
    op.drop_column("ocr_jobs", "page_map")
    # Note: PostgreSQL doesn't support removing enum values in downgrade
