from datetime import timedelta

import pytest
from sqlalchemy import func, select

from api.routes import courses
from backend.tests.sqlite_support import seed_submission
from core.background_jobs import database_now
from models.assignment import Submission
from models.background_job import BackgroundJob
from models.course import Course, CourseResource
from workers import job_task


def resource(s, course_id=None, path="courses/unique/object.txt"):
    row = CourseResource(course_id=course_id or s.a.id, name="object.txt", file_type="txt", file_path=path)
    s.db.add(row)
    s.db.commit()
    return row


@pytest.mark.asyncio
async def test_resource_deletion_and_cleanup_intent_roll_back_together(scoped_db, monkeypatch):
    s = scoped_db
    row = resource(s)

    async def fail_commit():
        raise RuntimeError("commit failed")

    def no_network(**kwargs):
        pytest.fail("Deletion must not call object storage inside its transaction")

    monkeypatch.setattr(s.adapter, "commit", fail_commit)
    monkeypatch.setattr(courses, "remove_object", no_network)
    with pytest.raises(RuntimeError, match="commit failed"):
        await courses.delete_resource(s.a.id, row.id, s.adapter, s.teacher)
    s.db.rollback()
    assert s.db.get(CourseResource, row.id) is not None
    assert s.db.scalar(select(func.count()).select_from(BackgroundJob)) == 0


@pytest.mark.asyncio
async def test_course_deletion_covers_submission_attachments_and_keeps_jobs_without_course(scoped_db, monkeypatch):
    s = scoped_db
    row = resource(s)
    submission = seed_submission(s)
    submission.file_path = "submissions/unique/answer.docx"
    s.db.commit()
    result = await courses.delete_course(s.a.id, s.adapter, s.teacher)
    assert result["minio_deleted"] == 0 and result["cleanup_pending"] == 2
    jobs = s.db.scalars(select(BackgroundJob)).all()
    assert {job.object_key for job in jobs} == {row.file_path, submission.file_path}
    assert all(job.state == "queued" and job.kind == "object_delete" for job in jobs)
    assert s.db.get(Course, s.a.id) is None
    assert s.db.get(Submission, submission.id) is None
    deleted = []
    from core import storage

    monkeypatch.setattr(
        storage,
        "get_minio_client",
        lambda: type("Storage", (), {"remove_object": lambda self, bucket, key: deleted.append((bucket, key))})(),
    )
    for job in jobs:
        assert job_task.execute_job(job.id, sessions=s.sessions)["status"] == "succeeded"
    assert {key for _, key in deleted} == {row.file_path, submission.file_path}


@pytest.mark.asyncio
async def test_shared_object_is_retained_until_its_last_global_reference_is_deleted(scoped_db, monkeypatch):
    from core import storage

    s = scoped_db
    first = resource(s)
    other = resource(s, s.b.id, first.file_path)
    await courses.delete_resource(s.a.id, first.id, s.adapter, s.teacher)
    job_id = s.db.scalar(select(BackgroundJob.id))
    deleted = []
    monkeypatch.setattr(
        storage,
        "get_minio_client",
        lambda: type("Storage", (), {"remove_object": lambda self, bucket, key: deleted.append(key)})(),
    )
    assert job_task.execute_job(job_id, sessions=s.sessions)["status"] == "retained_reference"
    assert deleted == []
    await courses.delete_resource(s.b.id, other.id, s.adapter, s.teacher)
    new_id = s.db.scalar(select(BackgroundJob.id).where(BackgroundJob.state == "queued"))
    assert new_id != job_id
    assert job_task.execute_job(new_id, sessions=s.sessions)["status"] == "succeeded"
    assert deleted == [first.file_path]


@pytest.mark.asyncio
async def test_cleanup_retries_storage_failure_without_rolling_back_business_deletion(scoped_db, monkeypatch):
    from core import storage

    s = scoped_db
    row = resource(s)
    await courses.delete_resource(s.a.id, row.id, s.adapter, s.teacher)
    job_id = s.db.scalar(select(BackgroundJob.id))

    def unavailable(*args):
        raise TimeoutError("private storage diagnostic")

    monkeypatch.setattr(storage, "get_minio_client", lambda: type("Storage", (), {"remove_object": unavailable})())
    assert job_task.execute_job(job_id, sessions=s.sessions)["status"] == "queued"
    s.db.expire_all()
    assert s.db.get(CourseResource, row.id) is None
    job = s.db.get(BackgroundJob, job_id)
    assert job.last_error_code == "object_storage_unavailable"
    job.available_at = database_now(s.db) - timedelta(seconds=1)
    s.db.commit()
    deleted = []
    monkeypatch.setattr(
        storage,
        "get_minio_client",
        lambda: type("Storage", (), {"remove_object": lambda self, bucket, key: deleted.append((bucket, key))})(),
    )
    assert job_task.execute_job(job_id, sessions=s.sessions)["status"] == "succeeded"
    s.db.expire_all()
    assert s.db.get(BackgroundJob, job_id).run_attempts == 2


@pytest.mark.parametrize("late_failure", [False, True])
def test_cleanup_lease_also_fences_late_success_and_failure(scoped_db, late_failure):
    from core.background_jobs import enqueue_job

    s = scoped_db
    job_id = enqueue_job(
        s.db,
        kind="object_delete",
        course_id=s.a.id,
        target_id=None,
        bucket="test-bucket",
        object_key="courses/unique/gone.txt",
    )
    s.db.commit()
    old, _ = job_task.claim(s.sessions, job_id)
    with s.sessions() as db:
        db.get(BackgroundJob, job_id).lease_until = database_now(db) - timedelta(seconds=1)
        db.commit()
    current, _ = job_task.claim(s.sessions, job_id)
    assert job_task.finalize(s.sessions, old, failed=late_failure)["status"] == "lease_lost"
    assert job_task.finalize(s.sessions, current)["status"] == "succeeded"


@pytest.mark.asyncio
async def test_legacy_empty_object_path_does_not_block_resource_deletion(scoped_db):
    s = scoped_db
    row = resource(s, path="")
    result = await courses.delete_resource(s.a.id, row.id, s.adapter, s.teacher)
    assert not result["cleanup_pending"]
    assert s.db.get(CourseResource, row.id) is None
    assert s.db.scalar(select(func.count()).select_from(BackgroundJob)) == 0


def test_live_submission_attachment_prevents_object_deletion(scoped_db, monkeypatch):
    from core.background_jobs import enqueue_job

    s = scoped_db
    submission = seed_submission(s)
    submission.file_path = "submissions/unique/answer.txt"
    job_id = enqueue_job(
        s.db,
        kind="object_delete",
        course_id=None,
        target_id=None,
        bucket="test-bucket",
        object_key=submission.file_path,
    )
    s.db.commit()

    def forbidden(work):
        pytest.fail("An attachment is still referenced")

    monkeypatch.setattr(job_task, "compute", forbidden)
    assert job_task.execute_job(job_id, sessions=s.sessions)["status"] == "retained_reference"
