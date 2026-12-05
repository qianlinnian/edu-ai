from datetime import timedelta
from io import BytesIO

from fastapi import UploadFile
import pytest
from sqlalchemy import delete, func, select

from api.routes import assignments, courses
from backend.tests.sqlite_support import seed_submission
from core.background_jobs import database_now, enqueue_job
from models.assignment import GradingResult, Submission, SubmissionStatus
from models.background_job import BackgroundJob
from models.course import CourseResource, ResourceChunk
from models.learning import StudentKnowledgeMastery
from workers import job_task


def grade(s):
    return {
        "score": 16,
        "max_score": 20,
        "overall_comment": "Valid",
        "strengths": [],
        "weaknesses": [],
        "annotations": [],
        "knowledge_point_scores": {str(s.ka.id): 80},
        "source": "test",
    }


def grading_job(s, **kwargs):
    submission = seed_submission(s)
    job_id = enqueue_job(s.db, kind="submission_grade", course_id=s.a.id, target_id=submission.id, **kwargs)
    s.db.commit()
    return submission.id, job_id


def test_compute_has_no_open_claim_transaction_and_duplicate_notification_is_harmless(scoped_db, monkeypatch):
    s = scoped_db
    submission_id, job_id = grading_job(s)
    sessions = []

    def factory():
        db = s.sessions()
        sessions.append(db)
        return db

    calls = []

    def compute(work):
        assert all(not db.in_transaction() for db in sessions)
        assert work.target.id == submission_id
        calls.append(1)
        return grade(s)

    monkeypatch.setattr(job_task, "compute", compute)
    assert job_task.execute_job(job_id, sessions=factory)["status"] == "graded"
    assert job_task.execute_job(job_id, sessions=factory)["status"] == "succeeded"
    s.db.expire_all()
    assert calls == [1]
    assert s.db.scalar(select(func.count()).select_from(GradingResult)) == 1
    assert s.db.scalar(select(StudentKnowledgeMastery.attempt_count)) == 1
    assert s.db.get(Submission, submission_id).status == SubmissionStatus.GRADED


@pytest.mark.parametrize("late_failure", [False, True])
def test_expired_attempt_cannot_finalize_over_a_new_owner(scoped_db, late_failure):
    s = scoped_db
    submission_id, job_id = grading_job(s)
    old, _ = job_task.claim(s.sessions, job_id)
    with s.sessions() as db:
        job = db.get(BackgroundJob, job_id)
        job.lease_until = database_now(db) - timedelta(seconds=1)
        db.commit()
    current, _ = job_task.claim(s.sessions, job_id)
    assert current.token != old.token
    assert job_task.finalize(s.sessions, old, grade(s), failed=late_failure)["status"] == "lease_lost"
    assert job_task.finalize(s.sessions, current, grade(s))["status"] == "graded"
    s.db.expire_all()
    assert s.db.scalar(select(StudentKnowledgeMastery.attempt_count)) == 1
    assert s.db.get(Submission, submission_id).status == SubmissionStatus.GRADED


def test_retries_are_bounded_and_terminal_failure_updates_business_state(scoped_db, monkeypatch):
    s = scoped_db
    submission_id, job_id = grading_job(s, max_attempts=2)

    def fail(work):
        raise RuntimeError("private supplier diagnostic")

    monkeypatch.setattr(job_task, "compute", fail)
    assert job_task.execute_job(job_id, sessions=s.sessions)["status"] == "queued"
    s.db.expire_all()
    job = s.db.get(BackgroundJob, job_id)
    assert job.run_attempts == 1 and s.db.get(Submission, submission_id).status == SubmissionStatus.PENDING
    job.available_at = database_now(s.db) - timedelta(seconds=1)
    s.db.commit()
    response = job_task.execute_job(job_id, sessions=s.sessions)
    assert response["status"] == "failed" and "private" not in str(response)
    s.db.expire_all()
    assert s.db.get(Submission, submission_id).status == SubmissionStatus.FAILED
    assert s.db.scalar(select(func.count()).select_from(GradingResult)) == 0
    assert s.db.scalar(select(func.count()).select_from(StudentKnowledgeMastery)) == 0


def test_expired_final_attempt_is_failed_by_recovery_without_another_model_call(scoped_db):
    s = scoped_db
    submission_id, job_id = grading_job(s, max_attempts=1)
    old, _ = job_task.claim(s.sessions, job_id)
    with s.sessions() as db:
        db.get(BackgroundJob, job_id).lease_until = database_now(db) - timedelta(seconds=1)
        db.commit()
    assert job_task.claim(s.sessions, job_id)[1]["status"] == "failed"
    assert job_task.finalize(s.sessions, old, grade(s))["status"] == "lease_lost"
    s.db.expire_all()
    assert s.db.get(Submission, submission_id).status == SubmissionStatus.FAILED


def resource_job(s):
    resource = CourseResource(course_id=s.a.id, name="notes.txt", file_type="txt", file_path="courses/test/unique.txt")
    s.db.add(resource)
    s.db.flush()
    job_id = enqueue_job(s.db, kind="resource_embedding", course_id=s.a.id, target_id=resource.id)
    s.db.commit()
    return resource.id, job_id


def test_embedding_takeover_preserves_new_chunks_against_late_failure(scoped_db):
    s = scoped_db
    resource_id, job_id = resource_job(s)
    old, _ = job_task.claim(s.sessions, job_id)
    with s.sessions() as db:
        db.get(BackgroundJob, job_id).lease_until = database_now(db) - timedelta(seconds=1)
        db.commit()
    current, _ = job_task.claim(s.sessions, job_id)
    assert job_task.finalize(s.sessions, current, (["new content"], [[0.0] * 1024]))["status"] == "processed"
    assert job_task.finalize(s.sessions, old, failed=True)["status"] == "lease_lost"
    s.db.expire_all()
    assert s.db.get(CourseResource, resource_id).processing_status == "processed"
    assert s.db.scalar(select(ResourceChunk.content)) == "new content"


def test_deleted_resource_cannot_be_resurrected_by_inflight_embedding(scoped_db):
    s = scoped_db
    resource_id, job_id = resource_job(s)
    work, _ = job_task.claim(s.sessions, job_id)
    s.db.execute(delete(CourseResource).where(CourseResource.id == resource_id))
    s.db.commit()
    assert job_task.finalize(s.sessions, work, (["obsolete"], [[0.0] * 1024]))["status"] == "cancelled"
    assert s.db.scalar(select(func.count()).select_from(ResourceChunk)) == 0


def test_assignment_edit_during_model_call_requeues_without_persisting_stale_grade(scoped_db):
    from models.assignment import Assignment

    s = scoped_db
    _, job_id = grading_job(s)
    work, _ = job_task.claim(s.sessions, job_id)
    with s.sessions() as db:
        db.get(Assignment, work.assignment.id).max_score = 200
        db.commit()
    assert job_task.finalize(s.sessions, work, grade(s))["status"] == "queued"
    assert s.db.scalar(select(func.count()).select_from(GradingResult)) == 0


@pytest.mark.asyncio
async def test_resource_upload_commits_a_durable_job_without_contacting_broker(scoped_db, monkeypatch):
    s = scoped_db
    monkeypatch.setattr(courses, "upload_bytes", lambda **kwargs: None)
    result = await courses.upload_resource(
        s.a.id, UploadFile(BytesIO(b"course material"), filename="notes.txt"), s.adapter, s.teacher
    )
    job = s.db.scalar(select(BackgroundJob))
    assert job.kind == "resource_embedding" and job.target_id == result["id"] and job.state == "queued"


@pytest.mark.asyncio
async def test_business_record_and_intent_roll_back_together(scoped_db, monkeypatch):
    s = scoped_db
    seed = seed_submission(s)

    async def capability(*args, **kwargs):
        return type("Capability", (), {"has_grading": True})()

    async def failed_commit():
        raise RuntimeError("simulated commit failure")

    monkeypatch.setattr(assignments, "get_published_course_agent_capability", capability)
    monkeypatch.setattr(s.adapter, "commit", failed_commit)
    with pytest.raises(RuntimeError, match="simulated commit failure"):
        await assignments.submit_assignment(seed.assignment_id, "new answer", None, s.adapter, s.student)
    assert s.db.scalar(select(func.count()).select_from(Submission)) == 1
    assert s.db.scalar(select(func.count()).select_from(BackgroundJob)) == 0


@pytest.mark.asyncio
@pytest.mark.parametrize("kind", ["submission", "resource"])
async def test_ambiguous_commit_never_deletes_a_possibly_referenced_object(scoped_db, monkeypatch, kind):
    s = scoped_db
    removed = []
    module = assignments if kind == "submission" else courses
    monkeypatch.setattr(module, "upload_bytes", lambda **kwargs: None)
    monkeypatch.setattr(module, "remove_object", lambda **kwargs: removed.append(kwargs))

    async def commit_then_disconnect():
        s.db.commit()
        raise ConnectionError("commit acknowledgement lost")

    monkeypatch.setattr(s.adapter, "commit", commit_then_disconnect)
    if kind == "submission":
        seed = seed_submission(s)

        async def capability(*args, **kwargs):
            return type("Capability", (), {"has_grading": True})()

        monkeypatch.setattr(assignments, "get_published_course_agent_capability", capability)
        request = assignments.submit_assignment(
            seed.assignment_id, None, UploadFile(BytesIO(b"answer"), filename="answer.txt"), s.adapter, s.student
        )
    else:
        request = courses.upload_resource(
            s.a.id, UploadFile(BytesIO(b"notes"), filename="notes.txt"), s.adapter, s.teacher
        )
    with pytest.raises(ConnectionError):
        await request
    assert removed == []
    assert s.db.scalar(select(func.count()).select_from(BackgroundJob)) == 1


def test_old_embedding_message_cannot_reset_exhausted_retry_budget(scoped_db, monkeypatch):
    from workers import embedding_task

    s = scoped_db
    resource_id, job_id = resource_job(s)
    resource = s.db.get(CourseResource, resource_id)
    resource.processing_status = "failed"
    job = s.db.get(BackgroundJob, job_id)
    job.state, job.completed_at = "failed", database_now(s.db)
    s.db.commit()
    monkeypatch.setattr(embedding_task, "SyncSessionLocal", s.sessions)
    assert embedding_task.process_resource.run(resource_id)["status"] == "failed"
    assert s.db.scalar(select(func.count()).select_from(BackgroundJob)) == 1


def test_legacy_read_cannot_restart_a_resource_that_failed_before_enqueue(scoped_db, monkeypatch):
    s = scoped_db
    resource_id, job_id = resource_job(s)
    original_enqueue = job_task.enqueue_job
    def interleaved_enqueue(db, **kwargs):
        # The durable attempt exhausted its budget after the old message's
        # unlocked metadata read, before that old message inserts an intent.
        job = db.get(BackgroundJob, job_id)
        job.state, job.completed_at = "failed", database_now(db)
        db.get(CourseResource, resource_id).processing_status = "failed"
        db.flush()
        return original_enqueue(db, **kwargs)
    def forbidden(work):
        pytest.fail("A terminal resource requires an explicit retry")
    monkeypatch.setattr(job_task, "enqueue_job", interleaved_enqueue)
    monkeypatch.setattr(job_task, "compute", forbidden)
    assert job_task.enqueue_legacy(s.sessions, kind="resource_embedding", target_id=resource_id)["status"] == "failed"
    s.db.expire_all()
    assert s.db.get(CourseResource, resource_id).processing_status == "failed"
    jobs = s.db.scalars(select(BackgroundJob)).all()
    assert all(job.run_attempts == 0 for job in jobs)
    assert {job.state for job in jobs} == {"failed", "cancelled"}


def test_rollout_reconciliation_recovers_only_missing_intents_and_respects_limit(scoped_db):
    from workers.dispatcher import reconcile_legacy

    s = scoped_db
    first = seed_submission(s)
    second = seed_submission(s)
    assert reconcile_legacy(s.sessions, limit=1)["submission_grade"] == 1
    assert reconcile_legacy(s.sessions, limit=1)["submission_grade"] == 1
    assert reconcile_legacy(s.sessions, limit=1)["submission_grade"] == 0
    assert set(s.db.scalars(select(BackgroundJob.target_id))) == {first.id, second.id}
