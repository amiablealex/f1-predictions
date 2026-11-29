"""Add session_results.q1/q2/q3_time_ms (classification page).

Revision ID: 20261129_quali_times
Revises: 20261121_results_source
Create Date: 2026-11-29
"""
from __future__ import annotations

import sqlalchemy as sa
from alembic import op


revision = "20261129_quali_times"
down_revision = "20261121_results_source"
branch_labels = None
depends_on = None


def upgrade() -> None:
    for col in ("q1_time_ms", "q2_time_ms", "q3_time_ms"):
        op.add_column("session_results", sa.Column(col, sa.Integer(), nullable=True))


def downgrade() -> None:
    for col in ("q3_time_ms", "q2_time_ms", "q1_time_ms"):
        op.drop_column("session_results", col)
