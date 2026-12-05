"""Bounded polling dispatcher. PostgreSQL is the queue; Celery wakes workers."""

import argparse
import logging
import time

from sqlalchemy import create_engine, exists, select, update
from sqlalchemy.orm import sessionmaker

from core.background_jobs import JOB_QUEUES, database_now, enqueue_job, reserve_notifications
from core.config import get_settings
from models.background_job import ACTIVE_JOB_STATES, BackgroundJob
from workers.celery_app import celery_app
from models.assignment import Assignment, GradingResult, Submission, SubmissionStatus
from models.course import CourseResource

logger = logging.getLogger(__name__)


def reconcile_legacy(sessions, *, limit=100):
    """Opt-in bounded rollout repair, excluding every target with job history."""
    ensured = {"submission_grade": 0, "resource_embedding": 0}
    with sessions() as db:
        submissions = db.execute(
            select(Submission.id, Assignment.course_id)
            .join(Assignment, Submission.assignment_id == Assignment.id)
            .where(
                Submission.status.in_([SubmissionStatus.PENDING, SubmissionStatus.GRADING]),
                ~exists(
                    select(BackgroundJob.id).where(
                        BackgroundJob.kind == "submission_grade", BackgroundJob.target_id == Submission.id
                    )
                ),
                ~exists(select(GradingResult.id).where(GradingResult.submission_id == Submission.id)),
            )
            .order_by(Submission.id)
            .limit(limit)
        ).all()
        resources = db.execute(
            select(CourseResource.id, CourseResource.course_id)
            .where(
                CourseResource.is_processed.is_(False),
                CourseResource.processing_status.in_(["pending", "processing"]),
                ~exists(
                    select(BackgroundJob.id).where(
                        BackgroundJob.kind == "resource_embedding", BackgroundJob.target_id == CourseResource.id
                    )
                ),
            )
            .order_by(CourseResource.id)
            .limit(limit)
        ).all()
        for kind, rows in (("submission_grade", submissions), ("resource_embedding", resources)):
            for target_id, course_id in rows:
                enqueue_job(db, kind=kind, target_id=target_id, course_id=course_id)
                ensured[kind] += 1
        db.commit()
    return ensured


def publish_notification(notification):
    celery_app.send_task(
        "workers.job_task.run_job",
        args=[notification.job_id],
        queue=JOB_QUEUES[notification.kind],
        retry=False,
        ignore_result=True,
        soft_time_limit=540,
        time_limit=600,
    )


def dispatch_once(sessions, *, publish=publish_notification, limit=20, budget_seconds=10):
    started = time.monotonic()
    sent = failed = reserved = 0
    for _ in range(limit):
        if time.monotonic() - started >= budget_seconds:
            break
        with sessions() as db:
            notifications = reserve_notifications(db, now=database_now(db), limit=1)
            db.commit()
        if not notifications:
            break
        note = notifications[0]
        reserved += 1
        error = None
        try:
            publish(note)
            sent += 1
        except Exception:
            error = "broker_unavailable"
            failed += 1
            logger.warning("Background notification unavailable (job_id=%s)", note.job_id)
        with sessions() as db:
            # A late publisher cannot overwrite a newer reservation or a result.
            values = {"last_notify_error_code": error}
            if error is None:
                values["last_notified_at"] = database_now(db)
            db.execute(
                update(BackgroundJob)
                .where(
                    BackgroundJob.id == note.job_id,
                    BackgroundJob.state.in_(ACTIVE_JOB_STATES),
                    BackgroundJob.notification_attempts == note.attempt,
                    BackgroundJob.notify_after == note.reservation_until,
                )
                .values(**values)
            )
            db.commit()
    return {"reserved": reserved, "sent": sent, "failed": failed}


def main():
    logging.basicConfig(level=logging.INFO)
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--once", action="store_true")
    parser.add_argument("--poll-interval", type=float, default=5)
    parser.add_argument(
        "--reconcile-existing", action="store_true", help="Ensure intents for at most 100 legacy targets per kind"
    )
    args = parser.parse_args()
    if args.poll_interval < 1:
        parser.error("poll interval must be at least one second")
    engine = create_engine(
        get_settings().DATABASE_SYNC_URL,
        pool_pre_ping=True,
        connect_args={"connect_timeout": 5, "options": "-c statement_timeout=10000 -c lock_timeout=3000"},
    )
    sessions = sessionmaker(engine, expire_on_commit=False)
    try:
        if args.reconcile_existing:
            logger.info("Legacy intents ensured: %s", reconcile_legacy(sessions))
        while True:
            try:
                result = dispatch_once(sessions)
                if result["sent"] or result["failed"]:
                    logger.info("Background notifications: %s", result)
            except Exception as exc:
                logger.warning("Dispatcher cycle failed (%s)", type(exc).__name__)
                if args.once:
                    raise SystemExit(1) from None
            if args.once:
                return
            time.sleep(args.poll_interval)
    finally:
        engine.dispose()


if __name__ == "__main__":
    main()
