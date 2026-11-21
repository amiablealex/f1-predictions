"""Add sessions.results_source (OpenF1 fallback / manual pole provenance).

Revision ID: 20261121_results_source
Revises: 20261111_global
Create Date: 2026-11-21
"""
from __future__ import annotations

import sqlalchemy as sa
from alembic import op


revision = "20261121_results_source"
down_revision = "20261111_global"
branch_labels = None
depends_on = None


def upgrade() -> None:
    op.add_column("sessions", sa.Column("results_source", sa.String(length=16), nullable=True))


def downgrade() -> None:
    op.drop_column("sessions", "results_source")
