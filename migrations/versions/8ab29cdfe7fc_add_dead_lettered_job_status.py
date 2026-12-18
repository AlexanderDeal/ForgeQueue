"""add dead lettered job status

Revision ID: 8ab29cdfe7fc
Revises: a5d46d7ec49d
"""

from collections.abc import Sequence

from alembic import op


revision: str = "8ab29cdfe7fc"
down_revision: str | None = "a5d46d7ec49d"
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None


def upgrade() -> None:
    op.drop_constraint("ck_jobs_status", "jobs", type_="check")
    op.create_check_constraint(
        "ck_jobs_status",
        "jobs",
        "status IN ('PENDING', 'QUEUED', 'PROCESSING', 'COMPLETED', "
        "'FAILED', 'RETRYING', 'DEAD_LETTERED')",
    )


def downgrade() -> None:
    # The previous constraint rejects DEAD_LETTERED, so convert those jobs to
    # FAILED, the closest earlier meaning, rather than let the rollback fail.
    op.execute("UPDATE jobs SET status = 'FAILED' WHERE status = 'DEAD_LETTERED'")
    op.drop_constraint("ck_jobs_status", "jobs", type_="check")
    op.create_check_constraint(
        "ck_jobs_status",
        "jobs",
        "status IN ('PENDING', 'QUEUED', 'PROCESSING', 'COMPLETED', "
        "'FAILED', 'RETRYING')",
    )
