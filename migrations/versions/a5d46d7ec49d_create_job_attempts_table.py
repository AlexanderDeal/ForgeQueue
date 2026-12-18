"""create job attempts table

Revision ID: a5d46d7ec49d
Revises: 7c1a5b4d9e20
"""

from collections.abc import Sequence

import sqlalchemy as sa
from alembic import op


revision: str = "a5d46d7ec49d"
down_revision: str | None = "7c1a5b4d9e20"
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None


def upgrade() -> None:
    op.create_table(
        "job_attempts",
        sa.Column("job_id", sa.Uuid(), nullable=False),
        sa.Column("attempt_number", sa.Integer(), autoincrement=False, nullable=False),
        sa.Column("worker", sa.String(length=255), nullable=False),
        sa.Column("started_at", sa.DateTime(timezone=True), nullable=False),
        sa.Column("finished_at", sa.DateTime(timezone=True), nullable=True),
        sa.Column("outcome", sa.String(length=20), nullable=True),
        sa.Column("error", sa.Text(), nullable=True),
        sa.CheckConstraint(
            "outcome IN ('SUCCEEDED', 'FAILED', 'ABANDONED')",
            name="ck_job_attempts_outcome",
        ),
        sa.CheckConstraint(
            "attempt_number >= 1", name="ck_job_attempts_attempt_number"
        ),
        sa.ForeignKeyConstraint(["job_id"], ["jobs.id"], ondelete="CASCADE"),
        sa.PrimaryKeyConstraint("job_id", "attempt_number"),
    )


def downgrade() -> None:
    op.drop_table("job_attempts")
