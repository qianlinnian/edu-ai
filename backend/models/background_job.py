"""Durable execution intent; broker messages are disposable notifications."""

from datetime import datetime, timezone
from uuid import uuid4

from sqlalchemy import CheckConstraint, DateTime, Index, Integer, JSON, String, and_, text
from sqlalchemy.orm import Mapped, mapped_column

from core.database import Base

ACTIVE_JOB_STATES = ("queued", "running")
TERMINAL_JOB_STATES = ("succeeded", "failed", "cancelled")


class BackgroundJob(Base):
    __tablename__ = "background_jobs"

    id: Mapped[str] = mapped_column(String(36), primary_key=True, default=lambda: str(uuid4()))
    kind: Mapped[str] = mapped_column(String(40), nullable=False)
    course_id: Mapped[int | None] = mapped_column(Integer, nullable=True)
    target_id: Mapped[int | None] = mapped_column(Integer, nullable=True)
    # No foreign keys to removable business records: retain a diagnostic history.
    state: Mapped[str] = mapped_column(String(20), nullable=False, default="queued", server_default="queued")
    payload: Mapped[dict] = mapped_column(JSON, nullable=False, default=dict)
    object_key: Mapped[str | None] = mapped_column(String(1024), nullable=True)
    bucket: Mapped[str | None] = mapped_column(String(200), nullable=True)
    available_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), nullable=False)
    notify_after: Mapped[datetime] = mapped_column(DateTime(timezone=True), nullable=False)
    run_attempts: Mapped[int] = mapped_column(Integer, nullable=False, default=0, server_default="0")
    notification_attempts: Mapped[int] = mapped_column(Integer, nullable=False, default=0, server_default="0")
    max_attempts: Mapped[int] = mapped_column(Integer, nullable=False, default=3, server_default="3")
    lease_token: Mapped[str | None] = mapped_column(String(36), nullable=True)
    lease_until: Mapped[datetime | None] = mapped_column(DateTime(timezone=True), nullable=True)
    retry_of: Mapped[str | None] = mapped_column(String(36), nullable=True)
    last_error_code: Mapped[str | None] = mapped_column(String(80), nullable=True)
    last_notify_error_code: Mapped[str | None] = mapped_column(String(80), nullable=True)
    last_notified_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True), nullable=True)
    created_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), nullable=False, default=lambda: datetime.now(timezone.utc)
    )
    updated_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), nullable=False, default=lambda: datetime.now(timezone.utc)
    )
    completed_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True), nullable=True)

    __table_args__ = (
        CheckConstraint(
            "state IN ('queued','running','succeeded','failed','cancelled')", name="ck_background_job_state"
        ),
        CheckConstraint(
            "kind IN ('submission_grade','resource_embedding','object_delete')", name="ck_background_job_kind"
        ),
        CheckConstraint(
            "run_attempts BETWEEN 0 AND max_attempts AND notification_attempts >= 0 AND max_attempts BETWEEN 1 AND 10",
            name="ck_background_job_attempts",
        ),
        CheckConstraint(
            "(kind = 'object_delete' AND target_id IS NULL AND bucket IS NOT NULL AND object_key IS NOT NULL) OR (kind <> 'object_delete' AND course_id IS NOT NULL AND target_id IS NOT NULL)",
            name="ck_background_job_target",
        ),
        CheckConstraint(
            "(state = 'running' AND lease_token IS NOT NULL AND lease_until IS NOT NULL) OR (state <> 'running' AND lease_token IS NULL AND lease_until IS NULL)",
            name="ck_background_job_lease",
        ),
        Index(
            "uq_background_job_active_target",
            "kind",
            "target_id",
            unique=True,
            postgresql_where=and_(text("state IN ('queued','running')"), text("target_id IS NOT NULL")),
            sqlite_where=and_(text("state IN ('queued','running')"), text("target_id IS NOT NULL")),
        ),
        Index(
            "uq_background_job_active_object",
            "bucket",
            "object_key",
            unique=True,
            postgresql_where=text("kind = 'object_delete' AND state IN ('queued','running')"),
            sqlite_where=text("kind = 'object_delete' AND state IN ('queued','running')"),
        ),
        Index("ix_background_job_dispatch", "state", "notify_after", "available_at"),
        Index("ix_background_job_lease", "state", "lease_until"),
    )
