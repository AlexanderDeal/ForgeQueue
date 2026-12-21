from datetime import datetime
from uuid import UUID

from sqlalchemy import (
    CheckConstraint,
    DateTime,
    ForeignKey,
    Integer,
    String,
    Text,
    Uuid,
)
from sqlalchemy.orm import DeclarativeBase, Mapped, mapped_column


class Base(DeclarativeBase):
    pass


class JobRecord(Base):
    __tablename__ = "jobs"

    __table_args__ = (
        CheckConstraint(
            "status IN ('PENDING', 'QUEUED', 'PROCESSING', 'COMPLETED', "
            "'FAILED', 'RETRYING', 'DEAD_LETTERED')",
            name="ck_jobs_status",
        ),
        CheckConstraint(
            "replayed_after_attempt >= 0", name="ck_jobs_replayed_after_attempt"
        ),
    )

    id: Mapped[UUID] = mapped_column(Uuid(as_uuid=True), primary_key=True)
    status: Mapped[str] = mapped_column(String(20), nullable=False)
    input_key: Mapped[str] = mapped_column(Text, nullable=False)
    output_key: Mapped[str | None] = mapped_column(Text, nullable=True)
    error: Mapped[str | None] = mapped_column(Text, nullable=True)
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), nullable=False)
    updated_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), nullable=False)
    replayed_after_attempt: Mapped[int] = mapped_column(
        Integer, nullable=False, default=0, server_default="0"
    )


class JobAttemptRecord(Base):
    __tablename__ = "job_attempts"

    __table_args__ = (
        # A NULL outcome (attempt still open) passes: CHECK rejects only FALSE.
        CheckConstraint(
            "outcome IN ('SUCCEEDED', 'FAILED', 'ABANDONED')",
            name="ck_job_attempts_outcome",
        ),
        CheckConstraint("attempt_number >= 1", name="ck_job_attempts_attempt_number"),
    )

    # The composite primary key forbids duplicate attempt numbers for a job,
    # and its leading job_id column also serves lookups of a job's attempts.
    job_id: Mapped[UUID] = mapped_column(
        Uuid(as_uuid=True),
        ForeignKey("jobs.id", ondelete="CASCADE"),
        primary_key=True,
    )
    attempt_number: Mapped[int] = mapped_column(
        Integer, primary_key=True, autoincrement=False
    )
    worker: Mapped[str] = mapped_column(String(255), nullable=False)
    started_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), nullable=False)
    finished_at: Mapped[datetime | None] = mapped_column(
        DateTime(timezone=True), nullable=True
    )
    outcome: Mapped[str | None] = mapped_column(String(20), nullable=True)
    error: Mapped[str | None] = mapped_column(Text, nullable=True)
