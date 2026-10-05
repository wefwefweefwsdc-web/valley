"""referral_bot

Revision ID: ref001
Revises: vocab002
Create Date: 2026-09-25

"""

from collections.abc import Sequence

import sqlalchemy as sa
from alembic import op

revision: str = "ref001"
down_revision: str | None = "vocab002"
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None


def _timestamps() -> list[sa.Column]:
    return [
        sa.Column(
            "created_at",
            sa.DateTime(timezone=True),
            server_default=sa.text("now()"),
            nullable=False,
        ),
        sa.Column(
            "updated_at",
            sa.DateTime(timezone=True),
            server_default=sa.text("now()"),
            nullable=False,
        ),
    ]


def upgrade() -> None:
    op.create_table(
        "referral_campaigns",
        sa.Column("id", sa.Integer(), primary_key=True),
        sa.Column("title", sa.String(200), nullable=False),
        sa.Column("is_active", sa.Boolean(), server_default=sa.text("false"), nullable=False),
        sa.Column("starts_at", sa.DateTime(timezone=True), nullable=True),
        sa.Column("ends_at", sa.DateTime(timezone=True), nullable=True),
        sa.Column("required_invites", sa.Integer(), server_default="5", nullable=False),
        sa.Column("prize_text", sa.Text(), nullable=True),
        sa.Column("rules_text", sa.Text(), nullable=True),
        sa.Column("welcome_text", sa.Text(), nullable=True),
        sa.Column("private_group_chat_id", sa.BigInteger(), nullable=True),
        sa.Column("private_group_invite_link", sa.String(255), nullable=True),
        sa.Column("photo_file_id", sa.String(255), nullable=True),
        sa.Column("last_recheck_at", sa.DateTime(timezone=True), nullable=True),
        sa.Column("last_recheck_stats", sa.JSON(), nullable=True),
        sa.Column("finalized_at", sa.DateTime(timezone=True), nullable=True),
        sa.Column("winner_tg_user_id", sa.Integer(), nullable=True),
        *_timestamps(),
    )

    op.create_table(
        "referral_channels",
        sa.Column("id", sa.Integer(), primary_key=True),
        sa.Column(
            "campaign_id",
            sa.Integer(),
            sa.ForeignKey("referral_campaigns.id", ondelete="CASCADE"),
            nullable=False,
        ),
        sa.Column("chat_id", sa.BigInteger(), nullable=False),
        sa.Column("username", sa.String(100), nullable=True),
        sa.Column("title", sa.String(255), nullable=False),
        sa.Column("join_url", sa.String(255), nullable=False),
        sa.Column("sort_order", sa.Integer(), server_default="0", nullable=False),
        sa.Column("is_active", sa.Boolean(), server_default=sa.text("true"), nullable=False),
        *_timestamps(),
        sa.UniqueConstraint("campaign_id", "chat_id", name="uq_referral_channels_campaign_chat"),
    )
    op.create_index("ix_referral_channels_campaign_id", "referral_channels", ["campaign_id"])

    op.create_table(
        "telegram_users",
        sa.Column("id", sa.Integer(), primary_key=True),
        sa.Column("tg_id", sa.BigInteger(), nullable=False),
        sa.Column("username", sa.String(64), nullable=True),
        sa.Column("first_name", sa.String(128), nullable=True),
        sa.Column("last_name", sa.String(128), nullable=True),
        sa.Column("language_code", sa.String(10), nullable=True),
        sa.Column("ref_code", sa.String(16), nullable=False),
        sa.Column(
            "campaign_id",
            sa.Integer(),
            sa.ForeignKey("referral_campaigns.id", ondelete="SET NULL"),
            nullable=True,
        ),
        sa.Column(
            "referred_by_id",
            sa.Integer(),
            sa.ForeignKey("telegram_users.id", ondelete="SET NULL"),
            nullable=True,
        ),
        sa.Column("referral_status", sa.String(20), nullable=True),
        sa.Column("counted_at", sa.DateTime(timezone=True), nullable=True),
        sa.Column("revoked_at", sa.DateTime(timezone=True), nullable=True),
        sa.Column("subscribed_verified_at", sa.DateTime(timezone=True), nullable=True),
        sa.Column("group_access_granted_at", sa.DateTime(timezone=True), nullable=True),
        sa.Column("group_joined_at", sa.DateTime(timezone=True), nullable=True),
        sa.Column("is_blocked", sa.Boolean(), server_default=sa.text("false"), nullable=False),
        sa.Column("is_disqualified", sa.Boolean(), server_default=sa.text("false"), nullable=False),
        sa.Column("disqualified_reason", sa.String(255), nullable=True),
        sa.Column(
            "user_id", sa.Integer(), sa.ForeignKey("users.id", ondelete="SET NULL"), nullable=True
        ),
        sa.Column("last_seen_at", sa.DateTime(timezone=True), nullable=True),
        *_timestamps(),
    )
    op.create_index("ix_telegram_users_tg_id", "telegram_users", ["tg_id"], unique=True)
    op.create_index("ix_telegram_users_ref_code", "telegram_users", ["ref_code"], unique=True)
    op.create_index("ix_telegram_users_referred_by_id", "telegram_users", ["referred_by_id"])
    op.create_index("ix_telegram_users_user_id", "telegram_users", ["user_id"])
    op.create_index(
        "ix_telegram_users_campaign_status_referrer",
        "telegram_users",
        ["campaign_id", "referral_status", "referred_by_id"],
    )

    # Added after telegram_users exists: the two tables reference each other.
    op.create_foreign_key(
        "fk_referral_campaigns_winner_tg_user_id",
        "referral_campaigns",
        "telegram_users",
        ["winner_tg_user_id"],
        ["id"],
        ondelete="SET NULL",
    )


def downgrade() -> None:
    op.drop_constraint(
        "fk_referral_campaigns_winner_tg_user_id", "referral_campaigns", type_="foreignkey"
    )
    op.drop_index("ix_telegram_users_campaign_status_referrer", table_name="telegram_users")
    op.drop_index("ix_telegram_users_user_id", table_name="telegram_users")
    op.drop_index("ix_telegram_users_referred_by_id", table_name="telegram_users")
    op.drop_index("ix_telegram_users_ref_code", table_name="telegram_users")
    op.drop_index("ix_telegram_users_tg_id", table_name="telegram_users")
    op.drop_table("telegram_users")
    op.drop_index("ix_referral_channels_campaign_id", table_name="referral_channels")
    op.drop_table("referral_channels")
    op.drop_table("referral_campaigns")
