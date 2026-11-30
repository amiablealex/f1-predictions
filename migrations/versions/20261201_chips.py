"""Chips (2027): chip_plays table, prediction_scores.multiplier, users.seen_notices.

Revision ID: 20261201_chips
Revises: 20261129_quali_times
Create Date: 2026-12-01
"""
from __future__ import annotations

import sqlalchemy as sa
from alembic import op


revision = "20261201_chips"
down_revision = "20261129_quali_times"
branch_labels = None
depends_on = None


def upgrade() -> None:
    op.create_table(
        "chip_plays",
        sa.Column("id", sa.Integer(), primary_key=True),
        sa.Column("user_id", sa.Integer(), sa.ForeignKey("users.id", ondelete="CASCADE"), nullable=False),
        sa.Column("round_id", sa.Integer(), sa.ForeignKey("rounds.id", ondelete="CASCADE"), nullable=False),
        sa.Column("season", sa.Integer(), nullable=False),
        sa.Column("half", sa.SmallInteger(), nullable=False),
        sa.Column("chip", sa.String(16), nullable=False),
        sa.Column("driver_id", sa.Integer(), sa.ForeignKey("drivers.id", ondelete="RESTRICT"), nullable=True),
        sa.Column("target_kind", sa.String(20), nullable=True),
        sa.Column("target_position", sa.Integer(), nullable=True),
        sa.Column("target_special_key", sa.String(40), nullable=True),
        sa.Column("created_at", sa.DateTime(timezone=True), nullable=False),
        sa.Column("updated_at", sa.DateTime(timezone=True), nullable=False),
        sa.UniqueConstraint("user_id", "season", "half", "chip", name="uq_chip_user_season_half_chip"),
        sa.UniqueConstraint("user_id", "round_id", name="uq_chip_user_round"),
        sa.CheckConstraint("chip IN ('double', 'triple', 'post_quali')", name="ck_chip_plays_chip"),
        sa.CheckConstraint("half IN (1, 2)", name="ck_chip_plays_half"),
    )
    op.create_index("ix_chip_plays_user_id", "chip_plays", ["user_id"])
    op.create_index("ix_chip_plays_round_id", "chip_plays", ["round_id"])
    op.add_column(
        "prediction_scores",
        sa.Column("multiplier", sa.SmallInteger(), nullable=False, server_default=sa.text("1")),
    )
    op.add_column(
        "users",
        sa.Column("seen_notices", sa.JSON(), nullable=False, server_default=sa.text("'[]'")),
    )


def downgrade() -> None:
    op.drop_column("users", "seen_notices")
    op.drop_column("prediction_scores", "multiplier")
    op.drop_index("ix_chip_plays_round_id", table_name="chip_plays")
    op.drop_index("ix_chip_plays_user_id", table_name="chip_plays")
    op.drop_table("chip_plays")
