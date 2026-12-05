"""Transactional outbox and lease operations; callers own their short transaction."""

from dataclasses import dataclass
from datetime import datetime, timedelta, timezone
from uuid import uuid4

from sqlalchemy import and_, func, or_, select
from sqlalchemy.dialects.postgresql import insert as pg_insert
from sqlalchemy.dialects.sqlite import insert as sqlite_insert

from models.background_job import ACTIVE_JOB_STATES, TERMINAL_JOB_STATES, BackgroundJob

JOB_QUEUES = {"submission_grade": "grading", "resource_embedding": "embedding", "object_delete": "celery"}


def utcnow():
    return datetime.now(timezone.utc)


def utc(value: datetime) -> datetime:
    return value.replace(tzinfo=timezone.utc) if value.tzinfo is None else value.astimezone(timezone.utc)


def database_now(db):
    if db.get_bind().dialect.name == "postgresql":
        return utc(db.execute(select(func.clock_timestamp())).scalar_one())
    return utcnow()


def new_job_values(
    *,
    kind: str,
    target_id: int | None,
    course_id: int | None,
    now: datetime | None = None,
    available_at: datetime | None = None,
    retry_of: str | None = None,
    max_attempts: int = 3,
    payload: dict | None = None,
    bucket: str | None = None,
    object_key: str | None = None,
):
    if kind not in JOB_QUEUES or not 1 <= max_attempts <= 10:
        raise ValueError("Invalid background job configuration")
    if kind == "object_delete" and (not bucket or not object_key):
        raise ValueError("Object cleanup requires an exact bucket and object key")
    if kind == "object_delete" and (
        target_id is not None or len(object_key.encode("utf-8")) > 1024 or len(bucket) > 63
    ):
        raise ValueError("Invalid object cleanup identity")
    if kind != "object_delete" and (target_id is None or course_id is None):
        raise ValueError("A business job requires target and course ids")
    now = now or utcnow()
    return dict(
        id=str(uuid4()),
        kind=kind,
        target_id=target_id,
        course_id=course_id,
        state="queued",
        available_at=available_at or now,
        notify_after=available_at or now,
        retry_of=retry_of,
        max_attempts=max_attempts,
        run_attempts=0,
        notification_attempts=0,
        payload=payload or {},
        bucket=bucket,
        object_key=object_key,
        created_at=now,
        updated_at=now,
    )


def enqueue_statement(bind, values):
    insert = pg_insert if bind.dialect.name == "postgresql" else sqlite_insert
    return insert(BackgroundJob).values(**values).on_conflict_do_nothing().returning(BackgroundJob.id)


def matching_active_job(values):
    criteria = [BackgroundJob.kind == values["kind"], BackgroundJob.state.in_(ACTIVE_JOB_STATES)]
    if values["kind"] == "object_delete":
        criteria.extend([BackgroundJob.bucket == values["bucket"], BackgroundJob.object_key == values["object_key"]])
    else:
        criteria.append(BackgroundJob.target_id == values["target_id"])
    statement = select(BackgroundJob.id).where(*criteria)
    # Keep a cleanup producer's last-reference deletion atomic with the worker's
    # global reference check. A cancelled conflict must be retried as a new job.
    return statement.with_for_update() if values["kind"] == "object_delete" else statement


def lock_job(db, job_id):
    """Caller acquires course/target locks first when business rows are involved."""
    return db.execute(
        select(BackgroundJob)
        .where(BackgroundJob.id == job_id)
        .with_for_update()
        .execution_options(populate_existing=True)
    ).scalar_one_or_none()


def enqueue_job(db, **kwargs) -> str:
    if "now" not in kwargs:
        kwargs["now"] = database_now(db)
    values = new_job_values(**kwargs)
    for _ in range(5):
        job_id = db.execute(enqueue_statement(db.get_bind(), values)).scalar_one_or_none()
        job_id = job_id or db.execute(matching_active_job(values)).scalar_one_or_none()
        if job_id:
            return job_id
        # The conflicting active intent may finish before the second statement.
    raise RuntimeError("Background intent remained busy; retry the transaction")


async def enqueue_job_async(db, **kwargs) -> str:
    if "now" not in kwargs:
        kwargs["now"] = (
            utc((await db.execute(select(func.clock_timestamp()))).scalar_one())
            if db.get_bind().dialect.name == "postgresql"
            else utcnow()
        )
    values = new_job_values(**kwargs)
    for _ in range(5):
        job_id = (await db.execute(enqueue_statement(db.get_bind(), values))).scalar_one_or_none()
        job_id = job_id or (await db.execute(matching_active_job(values))).scalar_one_or_none()
        if job_id:
            return job_id
    raise RuntimeError("Background intent remained busy; retry the transaction")


@dataclass(frozen=True)
class Notification:
    job_id: str
    kind: str
    reservation_until: datetime
    attempt: int


def reserve_notifications(db, *, now: datetime | None = None, limit: int = 20, resend_seconds: int = 30):
    now = now or utcnow()
    due = or_(BackgroundJob.state == "queued", and_(BackgroundJob.state == "running", BackgroundJob.lease_until <= now))
    jobs = (
        db.execute(
            select(BackgroundJob)
            .where(
                due,
                BackgroundJob.available_at <= now,
                BackgroundJob.notify_after <= now,
            )
            .order_by(BackgroundJob.notify_after, BackgroundJob.id)
            .limit(limit)
            .with_for_update(skip_locked=True)
        )
        .scalars()
        .all()
    )
    notifications = []
    for job in jobs:
        job.notify_after = now + timedelta(seconds=resend_seconds)
        job.notification_attempts += 1
        job.updated_at = now
        notifications.append(Notification(job.id, job.kind, job.notify_after, job.notification_attempts))
    return notifications


def finish_locked_job(job, state, *, now=None, error_code=None):
    if state not in TERMINAL_JOB_STATES:
        raise ValueError("Invalid terminal job state")
    now = now or utcnow()
    job.state, job.completed_at, job.updated_at = state, now, now
    job.last_error_code = error_code
    job.lease_token = job.lease_until = None


def claim_locked_job(job, *, now=None, lease_seconds=660):
    now = now or utcnow()
    if job.state in TERMINAL_JOB_STATES or utc(job.available_at) > now:
        return None
    if job.state == "running" and utc(job.lease_until) > now:
        return None
    if job.run_attempts >= job.max_attempts:
        finish_locked_job(job, "failed", now=now, error_code="attempts_exhausted")
        return None
    token = str(uuid4())
    job.state, job.lease_token = "running", token
    job.lease_until = now + timedelta(seconds=lease_seconds)
    job.run_attempts += 1
    job.updated_at = now
    job.last_error_code = None
    return token


def owns_lease(job, token, *, now=None):
    return job.state == "running" and job.lease_token == token and utc(job.lease_until) > (now or utcnow())


def finish_owned_job(job, token, state, *, now=None, error_code=None):
    now = now or utcnow()
    if not owns_lease(job, token, now=now):
        return False
    finish_locked_job(job, state, now=now, error_code=error_code)
    return True


def retry_locked_job(job, token, *, error_code, now=None, retry_seconds=30):
    now = now or utcnow()
    if not owns_lease(job, token, now=now):
        return False
    if job.run_attempts >= job.max_attempts:
        finish_locked_job(job, "failed", now=now, error_code=error_code)
    else:
        job.state = "queued"
        job.available_at = now + timedelta(seconds=retry_seconds * job.run_attempts)
        job.notify_after = job.available_at
        job.lease_token = job.lease_until = None
        job.last_error_code, job.updated_at = error_code, now
    return True
