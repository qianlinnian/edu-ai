"""Real PostgreSQL migration, uniqueness and fencing tests in disposable schemas."""

from concurrent.futures import ThreadPoolExecutor, TimeoutError as FutureTimeout
from datetime import timedelta
import os
import re
from pathlib import Path
from threading import Event
from uuid import uuid4

from alembic.migration import MigrationContext
from alembic.operations import Operations
from alembic.script import ScriptDirectory
import pytest
from sqlalchemy import create_engine, func, inspect, select, text
from sqlalchemy.orm import sessionmaker

from core.background_jobs import (
    claim_locked_job,
    database_now,
    enqueue_job,
    finish_owned_job,
    lock_job,
    retry_locked_job,
)
from core.config import get_settings
from models.background_job import BackgroundJob
from workers.dispatcher import dispatch_once
from core.database import Base
from models.assignment import Assignment, GradingResult, Submission, SubmissionStatus
from models.course import Course, CourseResource, KnowledgeUnit
from models.learning import StudentKnowledgeMastery
from models.learning import LearningAlert
from models.user import User, UserRole
from workers import job_task
from workers import dispatcher
from celery import Celery
from sqlalchemy import delete
from io import BytesIO
from core.storage import get_minio_client
from minio.error import S3Error

pytestmark = pytest.mark.skipif(
    os.environ.get("EDUAI_TEST_POSTGRES") != "1", reason="Explicit PostgreSQL opt-in required"
)


@pytest.fixture
def pg_jobs():
    schema = f"codex_test_{uuid4().hex}"
    assert re.fullmatch(r"codex_test_[0-9a-f]{32}", schema)
    engine = create_engine(
        get_settings().DATABASE_SYNC_URL,
        echo=False,
        connect_args={"connect_timeout": 5, "options": "-c statement_timeout=10000 -c lock_timeout=5000"},
    )
    scoped = engine.execution_options(schema_translate_map={None: schema})
    created = False
    try:
        with engine.begin() as db:
            db.execute(text(f'CREATE SCHEMA "{schema}"'))
            created = True
        with scoped.begin() as db:
            scripts = ScriptDirectory(str(Path(__file__).resolve().parents[1] / "alembic"))
            module = scripts.get_revision("bd4e72f19a31").module
            with Operations.context(MigrationContext.configure(db)):
                module.upgrade()
            assert {c["name"] for c in inspect(db).get_columns("background_jobs", schema=schema)} == set(
                BackgroundJob.__table__.columns.keys()
            )
        yield sessionmaker(scoped, expire_on_commit=False)
    finally:
        if created:
            assert re.fullmatch(r"codex_test_[0-9a-f]{32}", schema)
            with engine.begin() as db:
                db.execute(text(f'DROP SCHEMA "{schema}" CASCADE'))
        engine.dispose()


@pytest.fixture
def pg_business(pg_jobs):
    with pg_jobs() as db:
        Base.metadata.create_all(db.get_bind())
        teacher = User(
            username="job-teacher",
            email="teacher@example.invalid",
            full_name="Teacher",
            hashed_password="unused-test-value",
            role=UserRole.TEACHER,
        )
        student = User(
            username="job-student",
            email="student@example.invalid",
            full_name="Student",
            hashed_password="unused-test-value",
            role=UserRole.STUDENT,
        )
        db.add_all([teacher, student])
        db.flush()
        course = Course(name="Jobs", code="JOBS", domain="test", teacher_id=teacher.id)
        db.add(course)
        db.flush()
        knowledge = KnowledgeUnit(course_id=course.id, name="One concept", domain="test")
        assignment = Assignment(
            course_id=course.id, title="Job task", max_score=20, assignment_type="text", created_by=teacher.id
        )
        db.add_all([knowledge, assignment])
        db.flush()
        submission = Submission(
            assignment_id=assignment.id, student_id=student.id, content="Answer", status=SubmissionStatus.PENDING
        )
        db.add(submission)
        db.flush()
        job_id = enqueue_job(db, kind="submission_grade", course_id=course.id, target_id=submission.id)
        db.commit()
        return pg_jobs, job_id, submission.id, knowledge.id


def pg_grade(kp_id):
    return {
        "score": 16,
        "max_score": 20,
        "overall_comment": "Valid",
        "strengths": [],
        "weaknesses": [],
        "annotations": [],
        "knowledge_point_scores": {str(kp_id): 80},
        "source": "integration",
    }


def test_real_workers_share_one_claim_and_apply_mastery_once(pg_business, monkeypatch):
    sessions, job_id, submission_id, kp_id = pg_business
    computing, release = Event(), Event()
    calls = []

    def compute(work):
        calls.append(work.id)
        computing.set()
        assert release.wait(5)
        return pg_grade(kp_id)

    monkeypatch.setattr(job_task, "compute", compute)
    with ThreadPoolExecutor(max_workers=1) as pool:
        future = pool.submit(job_task.execute_job, job_id, sessions=sessions)
        try:
            assert computing.wait(5)
            assert job_task.execute_job(job_id, sessions=sessions)["status"] == "running"
        finally:
            release.set()
        assert future.result(timeout=5)["status"] == "graded"
    with sessions() as db:
        assert calls == [job_id]
        assert db.scalar(select(func.count()).select_from(GradingResult)) == 1
        assert db.scalar(select(StudentKnowledgeMastery.attempt_count)) == 1
        assert db.get(Submission, submission_id).status == SubmissionStatus.GRADED
        assert db.get(BackgroundJob, job_id).state == "succeeded"


def test_real_expired_worker_cannot_overwrite_replacement_results_or_failure(pg_business):
    sessions, job_id, _, kp_id = pg_business
    old, _ = job_task.claim(sessions, job_id)
    with sessions() as db:
        db.get(BackgroundJob, job_id).lease_until = database_now(db) - timedelta(seconds=1)
        db.commit()
    replacement, _ = job_task.claim(sessions, job_id)
    assert replacement.token != old.token
    assert job_task.finalize(sessions, old, pg_grade(kp_id))["status"] == "lease_lost"
    assert job_task.finalize(sessions, replacement, pg_grade(kp_id))["status"] == "graded"
    assert job_task.finalize(sessions, old, failed=True)["status"] == "lease_lost"
    with sessions() as db:
        assert db.scalar(select(GradingResult.score)) == 16
        assert db.scalar(select(StudentKnowledgeMastery.attempt_count)) == 1


def test_course_job_lock_allows_other_course_foreign_key_writes(pg_business):
    sessions, job_id, submission_id, _ = pg_business
    with sessions() as first:
        _, course, _, target = job_task.locked_context(first, job_id)
        # Student exercise/alert inserts take a FK KEY SHARE lock. A plain
        # FOR UPDATE here would deadlock with concurrent mastery writers.
        with sessions() as second:
            second.execute(text("SET LOCAL lock_timeout = '500ms'"))
            second.add(
                LearningAlert(
                    student_id=target.student_id,
                    course_id=course.id,
                    alert_type="knowledge_weak",
                    severity="medium",
                    message="Integration alert",
                )
            )
            second.commit()


def test_real_broker_outage_leaves_postgres_intent_recoverable(pg_jobs, monkeypatch):
    unavailable = Celery("outage-test", broker="redis://127.0.0.1:1/15")
    unavailable.conf.update(
        broker_connection_timeout=0.1, broker_transport_options={"socket_connect_timeout": 0.1, "socket_timeout": 0.1}
    )
    monkeypatch.setattr(dispatcher, "celery_app", unavailable)
    try:
        with pg_jobs() as db:
            job_id = enqueue(db)
            db.commit()
        response = dispatch_once(pg_jobs)
        assert response["failed"] == 1
        with pg_jobs() as db:
            job = db.get(BackgroundJob, job_id)
            assert job.state == "queued" and job.run_attempts == 0
            assert job.last_notify_error_code == "broker_unavailable"
    finally:
        unavailable.close()


def test_last_reference_deletion_cannot_reuse_a_cleanup_that_is_being_cancelled(pg_business, monkeypatch):
    sessions, _, submission_id, _ = pg_business
    key = "legacy/shared-object.txt"
    with sessions() as db:
        course_id = db.scalar(select(Assignment.course_id).join(Submission).where(Submission.id == submission_id))
        resource = CourseResource(course_id=course_id, name="shared.txt", file_type="txt", file_path=key)
        db.add(resource)
        db.flush()
        resource_id = resource.id
        first_id = enqueue_job(
            db, kind="object_delete", course_id=course_id, target_id=None, bucket="integration-bucket", object_key=key
        )
        db.commit()
    worker_locked, delete_started, inspect_references = Event(), Event(), Event()

    def hold_after_worker_lock(db):
        worker_locked.set()
        assert inspect_references.wait(5)
        return database_now(db)

    monkeypatch.setattr(job_task, "database_now", hold_after_worker_lock)

    def delete_last_reference():
        with sessions() as db:
            db.execute(delete(CourseResource).where(CourseResource.id == resource_id))
            delete_started.set()
            new_id = enqueue_job(
                db,
                kind="object_delete",
                course_id=course_id,
                target_id=None,
                bucket="integration-bucket",
                object_key=key,
            )
            db.commit()
            return new_id

    with ThreadPoolExecutor(max_workers=2) as pool:
        worker = pool.submit(job_task.claim, sessions, first_id)
        assert worker_locked.wait(5)
        producer = pool.submit(delete_last_reference)
        try:
            assert delete_started.wait(5)
            with pytest.raises(FutureTimeout):
                producer.result(timeout=0.1)
        finally:
            inspect_references.set()
        assert worker.result(timeout=5)[1]["status"] == "retained_reference"
        new_id = producer.result(timeout=5)
    assert new_id != first_id
    with sessions() as db:
        assert db.get(BackgroundJob, first_id).state == "cancelled"
        assert db.get(BackgroundJob, new_id).state == "queued"
        assert db.get(CourseResource, resource_id) is None


@pytest.mark.skipif(os.environ.get("EDUAI_TEST_MINIO") != "1", reason="Explicit MinIO opt-in required")
def test_real_minio_cleanup_uses_stored_bucket_and_is_idempotent(pg_business):
    sessions, _, _, _ = pg_business
    bucket = f"codex-test-{uuid4().hex}"
    assert re.fullmatch(r"codex-test-[0-9a-f]{32}", bucket)
    client = get_minio_client()
    created = False
    try:
        client.make_bucket(bucket)
        created = True
        client.put_object(bucket, "only-test-object.txt", BytesIO(b"integration object"), length=18)
        with sessions() as db:
            job_id = enqueue_job(
                db,
                kind="object_delete",
                target_id=None,
                course_id=None,
                bucket=bucket,
                object_key="only-test-object.txt",
            )
            db.commit()
        assert job_task.execute_job(job_id, sessions=sessions)["status"] == "succeeded"
        assert job_task.execute_job(job_id, sessions=sessions)["status"] == "succeeded"
        with pytest.raises(S3Error) as exc:
            client.stat_object(bucket, "only-test-object.txt")
        assert exc.value.code == "NoSuchKey"
        with sessions() as db:
            absent_id = enqueue_job(
                db, kind="object_delete", target_id=None, course_id=None, bucket=bucket, object_key="already-absent.txt"
            )
            db.commit()
        assert job_task.execute_job(absent_id, sessions=sessions)["status"] == "succeeded"
    finally:
        if created:
            assert re.fullmatch(r"codex-test-[0-9a-f]{32}", bucket)
            for obj in client.list_objects(bucket, recursive=True):
                client.remove_object(bucket, obj.object_name)
            client.remove_bucket(bucket)


def enqueue(db):
    return enqueue_job(db, kind="submission_grade", target_id=42, course_id=7, now=database_now(db))


def test_concurrent_enqueuers_share_one_active_job(pg_jobs):
    started = Event()
    pool = ThreadPoolExecutor(max_workers=1)
    try:
        with pg_jobs() as first:
            first_id = enqueue(first)

            def second_enqueue():
                with pg_jobs() as second:
                    second.execute(text("SET LOCAL lock_timeout = '3s'"))
                    started.set()
                    value = enqueue(second)
                    second.commit()
                    return value

            future = pool.submit(second_enqueue)
            assert started.wait(2)
            try:
                with pytest.raises(FutureTimeout):
                    future.result(timeout=0.1)
            finally:
                first.commit()
            assert future.result(timeout=5) == first_id
        with pg_jobs() as db:
            assert db.scalar(select(func.count()).select_from(BackgroundJob)) == 1
    finally:
        pool.shutdown(wait=True, cancel_futures=True)


def test_expired_reclaim_fences_both_late_success_and_failure(pg_jobs):
    with pg_jobs() as db:
        job_id = enqueue(db)
        db.commit()
        job = lock_job(db, job_id)
        old = claim_locked_job(job, now=database_now(db))
        db.commit()
    with pg_jobs() as db:
        job = lock_job(db, job_id)
        job.lease_until = database_now(db) - timedelta(seconds=1)
        db.commit()
    with pg_jobs() as db:
        job = lock_job(db, job_id)
        current = claim_locked_job(job, now=database_now(db))
        db.commit()
    with pg_jobs() as stale:
        job = lock_job(stale, job_id)
        assert not finish_owned_job(job, old, "succeeded", now=database_now(stale))
        assert not retry_locked_job(job, old, error_code="late_failure", now=database_now(stale))
        assert finish_owned_job(job, current, "succeeded", now=database_now(stale))
        stale.commit()
    with pg_jobs() as db:
        assert db.get(BackgroundJob, job_id).state == "succeeded"


def test_late_dispatch_failure_cannot_overwrite_a_new_notification(pg_jobs):
    with pg_jobs() as db:
        job_id = enqueue(db)
        db.commit()

    def stale_publisher(note):
        with pg_jobs() as db:
            job = lock_job(db, note.job_id)
            job.notification_attempts += 1
            job.last_notify_error_code = None
            db.commit()
        raise OSError("injected old notification failure")

    assert dispatch_once(pg_jobs, publish=stale_publisher)["failed"] == 1
    with pg_jobs() as db:
        job = db.get(BackgroundJob, job_id)
        assert job.notification_attempts == 2 and job.last_notify_error_code is None
