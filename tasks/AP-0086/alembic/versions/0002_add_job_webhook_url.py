"""Add optional webhook callback tracking columns on jobs.

Revision ID: 0002_add_job_webhook_url
Revises: 0001_initial_schema
Create Date: 2026-12-14 06:25:00.000000

"""
from __future__ import annotations

from collections.abc import Sequence

import sqlalchemy as sa

from alembic import op

revision: str = "0002_add_job_webhook_url"
down_revision: str | None = "0001_initial_schema"
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None


def upgrade() -> None:
    op.add_column("jobs", sa.Column("webhook_url", sa.String(length=2048), nullable=True))
    op.add_column("jobs", sa.Column("webhook_status", sa.String(length=16), nullable=True))
    op.add_column(
        "jobs",
        sa.Column("webhook_attempts", sa.Integer(), server_default="0", nullable=False),
    )
    op.add_column("jobs", sa.Column("webhook_last_error", sa.Text(), nullable=True))


def downgrade() -> None:
    op.drop_column("jobs", "webhook_last_error")
    op.drop_column("jobs", "webhook_attempts")
    op.drop_column("jobs", "webhook_status")
    op.drop_column("jobs", "webhook_url")
