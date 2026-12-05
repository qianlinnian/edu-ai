"""Durable jobs: short claim/finalize transactions around external work.

Lock order is course, assignment (grading), target, job. A lease fences *all*
database side effects, including failure handling and mastery updates.
"""

from copy import deepcopy
from dataclasses import dataclass
from types import SimpleNamespace

from sqlalchemy import delete, inspect, select

from core.background_jobs import (
    claim_locked_job,
    database_now,
    enqueue_job,
    finish_locked_job,
    finish_owned_job,
    lock_job,
    owns_lease,
    retry_locked_job,
)
from models.assignment import Assignment, GradingResult, Submission, SubmissionStatus
from models.background_job import BackgroundJob, TERMINAL_JOB_STATES
from models.course import Course, CourseResource, ResourceChunk
from workers.celery_app import celery_app


def snapshot(row):
    return SimpleNamespace(**{a.key: deepcopy(getattr(row, a.key)) for a in inspect(type(row)).column_attrs})


@dataclass(frozen=True)
class ClaimedJob:
    id: str
    kind: str
    token: str
    target: SimpleNamespace
    assignment: SimpleNamespace | None = None


def locked_context(db, job_id):
    # Read scalars only: never retain a stale ORM object before waiting on locks.
    meta = db.execute(
        select(BackgroundJob.kind, BackgroundJob.course_id, BackgroundJob.target_id).where(BackgroundJob.id == job_id)
    ).one_or_none()
    if meta is None:
        return None, None, None, None
    kind, course_id, target_id = meta
    if kind == "object_delete":
        return lock_job(db, job_id), None, None, None
    course = db.execute(
        select(Course)
        .where(Course.id == course_id)
        .with_for_update(key_share=True)
        .execution_options(populate_existing=True)
    ).scalar_one_or_none()
    assignment = target = None
    if course is not None and kind == "submission_grade":
        assignment_id = db.scalar(select(Submission.assignment_id).where(Submission.id == target_id))
        assignment = db.execute(
            select(Assignment)
            .where(Assignment.id == assignment_id)
            .with_for_update()
            .execution_options(populate_existing=True)
        ).scalar_one_or_none()
        target = db.execute(
            select(Submission)
            .where(Submission.id == target_id)
            .with_for_update()
            .execution_options(populate_existing=True)
        ).scalar_one_or_none()
        if assignment is None or assignment.course_id != course_id:
            target = None
    elif course is not None and kind == "resource_embedding":
        target = db.execute(
            select(CourseResource)
            .where(CourseResource.id == target_id, CourseResource.course_id == course_id)
            .with_for_update()
            .execution_options(populate_existing=True)
        ).scalar_one_or_none()
    return lock_job(db, job_id), course, assignment, target


def business_completed(db, job, target):
    if job.kind == "submission_grade":
        return (
            target.status == SubmissionStatus.GRADED
            or db.scalar(select(GradingResult.id).where(GradingResult.submission_id == target.id)) is not None
        )
    return target.is_processed


def set_failure_state(job, target):
    if job.kind == "submission_grade":
        target.status = SubmissionStatus.FAILED if job.state == "failed" else SubmissionStatus.PENDING
    else:
        target.processing_status = "failed" if job.state == "failed" else "pending"
        target.processing_error = "resource_processing_unavailable" if job.state == "failed" else None


def claim(sessions, job_id):
    with sessions() as db:
        job, course, assignment, target = locked_context(db, job_id)
        if job is None:
            return None, {"status": "not_found"}
        if job.state in TERMINAL_JOB_STATES:
            return None, {"status": job.state}
        now = database_now(db)  # PostgreSQL transaction_timestamp can predate lock waits.
        if job.kind == "object_delete":
            token = claim_locked_job(job, now=now)
            if token is None:
                db.commit()
                return None, {"status": job.state}
            referenced = (
                db.scalar(select(CourseResource.id).where(CourseResource.file_path == job.object_key).limit(1))
                is not None
            )
            referenced = (
                referenced
                or db.scalar(select(Submission.id).where(Submission.file_path == job.object_key).limit(1)) is not None
            )
            if referenced:
                finish_owned_job(job, token, "cancelled", now=now, error_code="object_still_referenced")
                db.commit()
                return None, {"status": "retained_reference"}
            work = ClaimedJob(job.id, job.kind, token, SimpleNamespace(bucket=job.bucket, object_key=job.object_key))
            db.commit()
            return work, None
        if course is None or target is None:
            finish_locked_job(job, "cancelled", now=now, error_code="target_missing")
            db.commit()
            return None, {"status": "cancelled"}
        if business_completed(db, job, target):
            finish_locked_job(job, "succeeded", now=now)
            db.commit()
            return None, {"status": "already_graded" if job.kind == "submission_grade" else "processed"}
        if job.kind == "submission_grade" and target.status not in {SubmissionStatus.PENDING, SubmissionStatus.GRADING}:
            finish_locked_job(job, "cancelled", now=now, error_code="target_not_pending")
            db.commit()
            return None, {"status": "not_pending"}
        if job.kind == "resource_embedding" and target.processing_status not in {"pending", "processing"}:
            finish_locked_job(job, "cancelled", now=now, error_code="target_not_pending")
            db.commit()
            return None, {"status": target.processing_status}
        token = claim_locked_job(job, now=now)
        if token is None:
            if job.state == "failed":
                set_failure_state(job, target)
            db.commit()
            return None, {"status": job.state}
        if job.kind == "submission_grade":
            target.status = SubmissionStatus.GRADING
        else:
            target.processing_status = "processing"
            target.processing_error = None
        work = ClaimedJob(job.id, job.kind, token, snapshot(target), snapshot(assignment) if assignment else None)
        db.commit()
        return work, None


def compute(work):
    if work.kind == "object_delete":
        from core.storage import get_minio_client
        from minio.error import S3Error

        try:
            get_minio_client().remove_object(work.target.bucket, work.target.object_key)
        except S3Error as exc:
            if exc.code not in {"NoSuchBucket", "NoSuchKey", "NoSuchObject"}:
                raise
        return None
    if work.kind == "submission_grade":
        from workers.grading_task import _grade_submission_content

        return _grade_submission_content(assignment=work.assignment, submission=work.target)
    from workers.embedding_task import prepare_resource

    return prepare_resource(work.target)


def finalize(sessions, work, result=None, *, failed=False):
    with sessions() as db:
        job, course, assignment, target = locked_context(db, work.id)
        now = database_now(db)
        if job is None or not owns_lease(job, work.token, now=now):
            return {"status": "lease_lost"}
        if job.kind == "object_delete":
            if failed:
                retry_locked_job(job, work.token, now=now, error_code="object_storage_unavailable")
            else:
                finish_owned_job(job, work.token, "succeeded", now=now)
            db.commit()
            return {"status": job.state}
        if course is None or target is None:
            finish_owned_job(job, work.token, "cancelled", now=now, error_code="target_missing")
            db.commit()
            return {"status": "cancelled"}
        if business_completed(db, job, target):
            finish_owned_job(job, work.token, "succeeded", now=now)
            db.commit()
            return {"status": "already_graded" if job.kind == "submission_grade" else "processed"}
        # A teacher may edit assignment inputs while the model is running.
        changed = work.assignment is not None and vars(snapshot(assignment)) != vars(work.assignment)
        if failed or changed:
            retry_locked_job(
                job, work.token, now=now, error_code="grading_inputs_changed" if changed else "processing_unavailable"
            )
            set_failure_state(job, target)
            db.commit()
            return {"status": job.state, "error_code": job.last_error_code}
        if job.kind == "submission_grade":
            from workers.grading_task import (
                _write_annotations,
                _update_mastery_from_grading,
                _refresh_learning_alerts_sync,
            )

            db.add(
                GradingResult(
                    submission_id=target.id,
                    **{
                        key: result[key]
                        for key in (
                            "score",
                            "max_score",
                            "overall_comment",
                            "strengths",
                            "weaknesses",
                            "knowledge_point_scores",
                        )
                    },
                )
            )
            _write_annotations(db, submission_id=target.id, course_id=course.id, annotations=result["annotations"])
            _update_mastery_from_grading(
                db,
                student_id=target.student_id,
                course_id=course.id,
                knowledge_point_scores=result["knowledge_point_scores"],
            )
            _refresh_learning_alerts_sync(db, course_id=course.id, student_id=target.student_id)
            target.status = SubmissionStatus.GRADED
            response = {"status": "graded", "score": result["score"], "first_success": True}
        else:
            chunks, embeddings = result
            db.execute(delete(ResourceChunk).where(ResourceChunk.resource_id == target.id))
            db.add_all(
                [
                    ResourceChunk(
                        resource_id=target.id,
                        course_id=course.id,
                        content=chunk,
                        chunk_index=i,
                        metadata_={
                            "resource_name": target.name,
                            "file_type": target.file_type,
                            "object_name": target.file_path,
                        },
                        embedding=embeddings[i],
                    )
                    for i, chunk in enumerate(chunks)
                ]
            )
            target.chunk_count, target.is_processed = len(chunks), True
            target.processing_status, target.processing_error = "processed", None
            response = {"status": "processed", "chunk_count": len(chunks)}
        # External I/O has finished. Finalization holds the ownership lock throughout.
        finish_owned_job(job, work.token, "succeeded", now=now)
        db.commit()
        return response


def execute_job(job_id, *, sessions=None):
    if sessions is None:
        from workers.grading_task import SyncSessionLocal

        sessions = SyncSessionLocal
    work, response = claim(sessions, job_id)
    if work is None:
        return response
    try:
        result = compute(work)
        return finalize(sessions, work, result)
    except Exception:
        # Includes transactional result-write failures: rollback before a fresh
        # owner check. Never leak supplier diagnostics or mutate a newer attempt.
        return finalize(sessions, work, failed=True)


@celery_app.task(
    name="workers.job_task.run_job",
    ignore_result=True,
    acks_late=True,
    reject_on_worker_lost=True,
    soft_time_limit=540,
    time_limit=600,
)
def run_job(job_id: str):
    return execute_job(job_id)


def enqueue_legacy(sessions, *, kind, target_id):
    """Old queued task names bridge to the same deduplicated intent."""
    with sessions() as db:
        if kind == "submission_grade":
            row = db.execute(
                select(Submission.status, Assignment.course_id)
                .join(Assignment, Submission.assignment_id == Assignment.id)
                .where(Submission.id == target_id)
            ).one_or_none()
            if row is None:
                return {"status": "not_found"}
            if row.status == SubmissionStatus.GRADED:
                return {"status": "already_graded"}
            if row.status != SubmissionStatus.PENDING:
                return {"status": "not_pending"}
            course_id = row.course_id
        else:
            row = db.execute(
                select(CourseResource.course_id, CourseResource.is_processed, CourseResource.processing_status).where(
                    CourseResource.id == target_id
                )
            ).one_or_none()
            if row is None:
                return {"status": "not_found"}
            if row.is_processed:
                return {"status": "processed"}
            if row.processing_status not in {"pending", "processing"}:
                return {"status": row.processing_status}
            course_id = row.course_id
        job_id = enqueue_job(db, kind=kind, course_id=course_id, target_id=target_id)
        db.commit()
    return execute_job(job_id, sessions=sessions)
