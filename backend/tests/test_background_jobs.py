from datetime import datetime, timedelta, timezone

import pytest
from sqlalchemy import func, select
from sqlalchemy.exc import IntegrityError

from core.background_jobs import (
    claim_locked_job,
    enqueue_job,
    finish_locked_job,
    finish_owned_job,
    reserve_notifications,
    retry_locked_job,
)
from models.background_job import BackgroundJob
from workers import dispatcher
from backend.tests.sqlite_support import memory_database

NOW = datetime(2026, 12, 6, tzinfo=timezone.utc)


@pytest.fixture
def jobs_db(monkeypatch):
    engine, sessions = memory_database()
    monkeypatch.setattr(dispatcher, "database_now", lambda db: NOW)
    yield sessions
    engine.dispose()


def enqueue(db, **kwargs):
    return enqueue_job(db, kind="submission_grade", target_id=42, course_id=7, now=NOW, **kwargs)


def test_job_intent_rolls_back_with_business_transaction(jobs_db):
    with jobs_db() as db:
        enqueue(db)
        db.rollback()
    with jobs_db() as db:
        assert db.scalar(select(func.count()).select_from(BackgroundJob)) == 0


def test_active_target_is_unique_but_explicit_retry_keeps_history(jobs_db):
    with jobs_db() as db:
        first = enqueue(db)
        assert enqueue(db) == first
        job = db.get(BackgroundJob, first)
        finish_locked_job(job, "failed", now=NOW, error_code="model_unavailable")
        db.flush()
        second = enqueue(db, retry_of=first)
        assert second != first
        db.commit()
    with jobs_db() as db:
        assert db.scalar(select(func.count()).select_from(BackgroundJob)) == 2
        assert db.get(BackgroundJob, second).retry_of == first


def test_broker_failure_preserves_intent_and_does_not_consume_execution_budget(jobs_db):
    with jobs_db() as db:
        job_id = enqueue(db)
        db.commit()

    def unavailable(note):
        raise OSError("private broker diagnostic")

    result = dispatcher.dispatch_once(jobs_db, publish=unavailable)
    with jobs_db() as db:
        job = db.get(BackgroundJob, job_id)
        assert result == {"reserved": 1, "sent": 0, "failed": 1}
        assert job.state == "queued" and job.run_attempts == 0
        assert job.last_notify_error_code == "broker_unavailable"
        assert "private" not in str(job.payload)


def test_dispatch_budget_does_not_reserve_unsent_tail_or_starve_other_queues(jobs_db, monkeypatch):
    clock = [0]
    monkeypatch.setattr(dispatcher.time, "monotonic", lambda: clock[0])
    with jobs_db() as db:
        first = enqueue(db)
        second = enqueue_job(db, kind="resource_embedding", course_id=7, target_id=43, now=NOW)
        # Fix order so one slow queue would dominate a repeated whole-batch reservation.
        db.get(BackgroundJob, first).notify_after = NOW - timedelta(seconds=2)
        db.get(BackgroundJob, second).notify_after = NOW - timedelta(seconds=1)
        db.commit()
    sent = []

    def slow_publish(note):
        sent.append(note.job_id)
        clock[0] += 11

    assert dispatcher.dispatch_once(jobs_db, publish=slow_publish)["reserved"] == 1
    with jobs_db() as db:
        assert db.get(BackgroundJob, second).notification_attempts == 0
    assert dispatcher.dispatch_once(jobs_db, publish=slow_publish)["sent"] == 1
    assert sent == [first, second]


def test_lost_or_unclaimed_notification_is_sent_again(jobs_db):
    with jobs_db() as db:
        job_id = enqueue(db)
        db.commit()
    sent = []
    assert dispatcher.dispatch_once(jobs_db, publish=lambda note: sent.append(note.job_id))["sent"] == 1
    assert dispatcher.dispatch_once(jobs_db, publish=lambda note: sent.append(note.job_id))["sent"] == 0
    with jobs_db() as db:
        job = db.get(BackgroundJob, job_id)
        job.notify_after = NOW - timedelta(seconds=1)
        db.commit()
    assert dispatcher.dispatch_once(jobs_db, publish=lambda note: sent.append(note.job_id))["sent"] == 1
    assert sent == [job_id, job_id]


def test_late_broker_error_cannot_overwrite_a_newer_reservation(jobs_db):
    with jobs_db() as db:
        job_id = enqueue(db)
        db.commit()

    def late_error(note):
        with jobs_db() as db:
            job = db.get(BackgroundJob, note.job_id)
            job.notification_attempts += 1
            # Same timestamp deliberately: the notification sequence fences ABA.
            job.last_notify_error_code = None
            db.commit()
        raise OSError("stale publisher")

    dispatcher.dispatch_once(jobs_db, publish=late_error)
    with jobs_db() as db:
        job = db.get(BackgroundJob, job_id)
        assert job.notification_attempts == 2
        assert job.last_notify_error_code is None


def test_pending_retry_is_not_notified_before_available_time(jobs_db):
    with jobs_db() as db:
        enqueue(db, available_at=NOW + timedelta(minutes=1))
        db.commit()
    assert dispatcher.dispatch_once(jobs_db, publish=lambda note: pytest.fail("too early"))["reserved"] == 0


def test_expired_owner_cannot_finalize_or_fail_a_reclaimed_job(jobs_db):
    with jobs_db() as db:
        job = db.get(BackgroundJob, enqueue(db))
        old = claim_locked_job(job, now=NOW, lease_seconds=1)
        assert claim_locked_job(job, now=NOW) is None
        new_time = NOW + timedelta(seconds=2)
        new = claim_locked_job(job, now=new_time)
        assert old != new and job.run_attempts == 2
        assert not finish_owned_job(job, old, "succeeded", now=new_time)
        assert not retry_locked_job(job, old, error_code="late_failure", now=new_time)
        assert finish_owned_job(job, new, "succeeded", now=new_time)
        assert job.state == "succeeded" and job.last_error_code is None
        db.commit()


def test_expired_last_attempt_finishes_instead_of_running_forever(jobs_db):
    with jobs_db() as db:
        job = db.get(BackgroundJob, enqueue(db, max_attempts=1))
        assert claim_locked_job(job, now=NOW, lease_seconds=1)
        assert claim_locked_job(job, now=NOW + timedelta(seconds=2)) is None
        assert job.state == "failed" and job.last_error_code == "attempts_exhausted"
        assert job.lease_token is None and job.lease_until is None
        db.commit()


def test_retry_backoff_and_execution_budget_are_independent_of_delivery(jobs_db):
    with jobs_db() as db:
        job = db.get(BackgroundJob, enqueue(db, max_attempts=2))
        first = claim_locked_job(job, now=NOW)
        assert retry_locked_job(job, first, error_code="model_unavailable", now=NOW)
        assert job.state == "queued" and job.run_attempts == 1
        assert claim_locked_job(job, now=NOW + timedelta(seconds=29)) is None
        later = NOW + timedelta(seconds=30)
        second = claim_locked_job(job, now=later)
        assert retry_locked_job(job, second, error_code="model_unavailable", now=later)
        assert job.state == "failed" and job.run_attempts == 2
        db.commit()


def test_expired_running_notifications_are_still_rate_limited(jobs_db):
    with jobs_db() as db:
        job = db.get(BackgroundJob, enqueue(db))
        claim_locked_job(job, now=NOW, lease_seconds=1)
        job.notify_after = NOW + timedelta(minutes=1)
        db.flush()
        assert reserve_notifications(db, now=NOW + timedelta(seconds=2)) == []
        assert len(reserve_notifications(db, now=NOW + timedelta(minutes=1))) == 1


def test_database_rejects_running_state_without_a_lease(jobs_db):
    with jobs_db() as db:
        job = db.get(BackgroundJob, enqueue(db))
        job.state = "running"
        with pytest.raises(IntegrityError):
            db.flush()
        db.rollback()
