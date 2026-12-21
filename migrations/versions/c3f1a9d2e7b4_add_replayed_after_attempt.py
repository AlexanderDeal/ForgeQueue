"""add replayed_after_attempt to jobs

Revision ID: c3f1a9d2e7b4
Revises: 5ed97af7b215

The retry limit is now counted from job_attempts rather than from the
attempt number carried in a Redis message, which a crash can lose. A replay
gives a dead-lettered job a fresh set of attempts, so the job records where
that set starts: attempts numbered at or below replayed_after_attempt do not
count.

Adding a column with a default is safe while the previous version is still
running: it neither reads nor writes the column.
"""

from collections.abc import Sequence

import sqlalchemy as sa
from alembic import op


revision: str = "c3f1a9d2e7b4"
down_revision: str | None = "5ed97af7b215"
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None


def upgrade() -> None:
    op.add_column(
        "jobs",
        sa.Column(
            "replayed_after_attempt", sa.Integer(), nullable=False, server_default="0"
        ),
    )
    op.create_check_constraint(
        "ck_jobs_replayed_after_attempt", "jobs", "replayed_after_attempt >= 0"
    )


def downgrade() -> None:
    op.drop_constraint("ck_jobs_replayed_after_attempt", "jobs", type_="check")
    op.drop_column("jobs", "replayed_after_attempt")
