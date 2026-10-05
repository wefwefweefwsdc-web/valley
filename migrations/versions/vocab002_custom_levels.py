"""vocab_custom_levels

Revision ID: vocab002
Revises: polls002
Create Date: 2026-07-19

"""
from typing import Sequence, Union

from alembic import op
import sqlalchemy as sa

revision: str = 'vocab002'
down_revision: Union[str, None] = 'polls002'
branch_labels: Union[str, Sequence[str], None] = None
depends_on: Union[str, Sequence[str], None] = None


def upgrade() -> None:
    op.create_table(
        'vocab_levels',
        sa.Column('id', sa.Integer(), primary_key=True),
        sa.Column('user_id', sa.Integer(), sa.ForeignKey('users.id', ondelete='CASCADE'), nullable=False),
        sa.Column('name', sa.String(100), nullable=False),
        sa.Column('description', sa.String(500), nullable=True),
        sa.Column('created_at', sa.DateTime(timezone=True), server_default=sa.text('now()'), nullable=False),
        sa.Column('updated_at', sa.DateTime(timezone=True), server_default=sa.text('now()'), nullable=False),
    )
    op.create_index('ix_vocab_levels_user_id', 'vocab_levels', ['user_id'])

    op.create_table(
        'vocab_words',
        sa.Column('id', sa.Integer(), primary_key=True),
        sa.Column('level_id', sa.Integer(), sa.ForeignKey('vocab_levels.id', ondelete='CASCADE'), nullable=False),
        sa.Column('word', sa.String(100), nullable=False),
        sa.Column('definition', sa.Text(), nullable=False),
        sa.Column('synonym', sa.String(200), nullable=True),
        sa.Column('antonym', sa.String(200), nullable=True),
        sa.Column('example_sentence', sa.Text(), nullable=True),
        sa.Column('context_passage', sa.Text(), nullable=True),
        sa.Column('context_answer', sa.String(200), nullable=True),
        sa.Column('created_at', sa.DateTime(timezone=True), server_default=sa.text('now()'), nullable=False),
        sa.Column('updated_at', sa.DateTime(timezone=True), server_default=sa.text('now()'), nullable=False),
    )
    op.create_index('ix_vocab_words_level_id', 'vocab_words', ['level_id'])

    op.create_table(
        'vocab_quiz_attempts',
        sa.Column('id', sa.Integer(), primary_key=True),
        sa.Column('level_id', sa.Integer(), sa.ForeignKey('vocab_levels.id', ondelete='CASCADE'), nullable=False),
        sa.Column('user_id', sa.Integer(), sa.ForeignKey('users.id', ondelete='CASCADE'), nullable=False),
        sa.Column('score', sa.Integer(), nullable=False),
        sa.Column('total', sa.Integer(), nullable=False),
        sa.Column('results', sa.JSON(), nullable=False, server_default='[]'),
        sa.Column('created_at', sa.DateTime(timezone=True), server_default=sa.text('now()'), nullable=False),
        sa.Column('updated_at', sa.DateTime(timezone=True), server_default=sa.text('now()'), nullable=False),
    )
    op.create_index('ix_vocab_quiz_attempts_level_id', 'vocab_quiz_attempts', ['level_id'])
    op.create_index('ix_vocab_quiz_attempts_user_id', 'vocab_quiz_attempts', ['user_id'])


def downgrade() -> None:
    op.drop_index('ix_vocab_quiz_attempts_user_id', table_name='vocab_quiz_attempts')
    op.drop_index('ix_vocab_quiz_attempts_level_id', table_name='vocab_quiz_attempts')
    op.drop_table('vocab_quiz_attempts')
    op.drop_index('ix_vocab_words_level_id', table_name='vocab_words')
    op.drop_table('vocab_words')
    op.drop_index('ix_vocab_levels_user_id', table_name='vocab_levels')
    op.drop_table('vocab_levels')
