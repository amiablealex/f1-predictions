"""Add late_entry_grants (admin-granted post-deadline edits).

Revision ID: 20261206_late_entry
Revises: 20261129_quali_times
Create Date: 2026-12-06
"""
from __future__ import annotations

import sqlalchemy as sa
from alembic import op


revision = "20261206_late_entry"
down_revision = "20261129_quali_times"
branch_labels = None
depends_on = None


def upgrade() -> None:
    op.create_table(
        "late_entry_grants",
        sa.Column("id", sa.Integer(), primary_key=True),
        sa.Column("round_id", sa.Integer(), sa.ForeignKey("rounds.id", ondelete="CASCADE"), nullable=False),
        sa.Column("user_id", sa.Integer(), sa.ForeignKey("users.id", ondelete="CASCADE"), nullable=False),
        sa.Column("expires_at", sa.DateTime(timezone=True), nullable=False),
        sa.Column("created_at", sa.DateTime(timezone=True), nullable=False),
        sa.UniqueConstraint("round_id", "user_id", name="uq_late_entry_round_user"),
    )
    op.create_index("ix_late_entry_grants_round_id", "late_entry_grants", ["round_id"])
    op.create_index("ix_late_entry_grants_user_id", "late_entry_grants", ["user_id"])


def downgrade() -> None:
    op.drop_index("ix_late_entry_grants_user_id", table_name="late_entry_grants")
    op.drop_index("ix_late_entry_grants_round_id", table_name="late_entry_grants")
    op.drop_table("late_entry_grants")
