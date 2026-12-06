"""Transactional migration and cross-entry-point races, in disposable PG schemas."""

import asyncio
import os
from pathlib import Path
import re
from types import SimpleNamespace
from uuid import uuid4

from alembic.migration import MigrationContext
from alembic.operations import Operations
from alembic.script import ScriptDirectory
import pytest
from sqlalchemy import create_engine, func, inspect, select, text
from sqlalchemy.ext.asyncio import async_sessionmaker, create_async_engine
from sqlalchemy.orm import sessionmaker
from sqlalchemy.exc import DBAPIError

from api.routes import courses
from core.background_jobs import enqueue_job
from core.config import get_settings
from core.database import Base
from education import exercise_engine
from models.assignment import Assignment, GradingResult, Submission, SubmissionStatus
from models.course import Course, Enrollment, KnowledgeUnit
from models.exercise import ExerciseAttempt, ExercisePool, ExerciseType
from models.learning import StudentKnowledgeMastery
from models.user import User, UserRole
from workers import job_task

pytestmark = pytest.mark.skipif(
    os.environ.get("EDUAI_TEST_POSTGRES") != "1", reason="Explicit PostgreSQL opt-in required"
)


def migration(connection, schema):
    assert re.fullmatch(r"codex_test_[0-9a-f]{32}", schema)
    # raw LOCK/SELECT in the migration must resolve only to the disposable schema.
    connection.execute(text(f'SET LOCAL search_path TO "{schema}", public'))
    module = ScriptDirectory(str(Path(__file__).resolve().parents[1] / "alembic")).get_revision("d87a9c2f61e4").module
    with Operations.context(MigrationContext.configure(connection)):
        module.upgrade()


@pytest.fixture
def legacy_state():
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
        Base.metadata.create_all(scoped)
        with scoped.begin() as db:
            for table, constraint in (
                ("enrollments", "uq_enrollment_student_course"),
                ("student_knowledge_mastery", "uq_mastery_student_knowledge"),
            ):
                db.execute(text(f'ALTER TABLE "{schema}".{table} DROP CONSTRAINT {constraint}'))
        sessions = sessionmaker(scoped, expire_on_commit=False)
        with sessions() as db:
            teacher = User(
                username="teacher",
                email="teacher@example.invalid",
                full_name="Teacher",
                hashed_password="unused-test-value",
                role=UserRole.TEACHER,
            )
            student = User(
                username="student",
                email="student@example.invalid",
                full_name="Student",
                hashed_password="unused-test-value",
                role=UserRole.STUDENT,
            )
            db.add_all([teacher, student])
            db.flush()
            course = Course(name="Concurrency", code="CONCURRENT", domain="test", teacher_id=teacher.id)
            db.add(course)
            db.flush()
            kp = KnowledgeUnit(course_id=course.id, name="Concept", domain="test")
            assignment = Assignment(
                course_id=course.id, title="20 point task", max_score=20, assignment_type="text", created_by=teacher.id
            )
            db.add_all([kp, assignment])
            db.flush()
            exercise = ExercisePool(
                course_id=course.id,
                exercise_type=ExerciseType.CHOICE,
                difficulty=2,
                question="Question",
                answer="A",
                knowledge_point_ids=[kp.id],
            )
            submission = Submission(
                assignment_id=assignment.id, student_id=student.id, content="Answer", status=SubmissionStatus.PENDING
            )
            db.add_all([exercise, submission])
            db.flush()
            job_id = enqueue_job(db, kind="submission_grade", course_id=course.id, target_id=submission.id)
            db.commit()
            state = SimpleNamespace(
                schema=schema,
                engine=scoped,
                sessions=sessions,
                student=SimpleNamespace(id=student.id, role=UserRole.STUDENT),
                teacher=SimpleNamespace(id=teacher.id, role=UserRole.TEACHER),
                course_id=course.id,
                kp_id=kp.id,
                exercise_id=exercise.id,
                submission_id=submission.id,
                job_id=job_id,
            )
        yield state
    finally:
        if created:
            assert re.fullmatch(r"codex_test_[0-9a-f]{32}", schema)
            with engine.begin() as db:
                db.execute(text(f'DROP SCHEMA "{schema}" CASCADE'))
        engine.dispose()


@pytest.fixture
def state(legacy_state):
    s = legacy_state
    with s.engine.begin() as db:
        migration(db, s.schema)
    return s


@pytest.mark.parametrize("duplicate_table", ["enrollments", "student_knowledge_mastery"])
def test_migration_rejects_duplicates_without_rewriting_or_partially_constraining(legacy_state, duplicate_table):
    s = legacy_state
    with s.sessions() as db:
        if duplicate_table == "enrollments":
            rows = [Enrollment(student_id=s.student.id, course_id=s.course_id) for _ in range(2)]
        else:
            rows = [
                StudentKnowledgeMastery(
                    student_id=s.student.id, knowledge_unit_id=s.kp_id, mastery_score=score, attempt_count=count
                )
                for score, count in ((0.2, 3), (0.8, 9))
            ]
        db.add_all(rows)
        db.commit()
    with pytest.raises(DBAPIError, match="1 duplicate group"):
        with s.engine.begin() as db:
            migration(db, s.schema)
    with s.sessions() as db:
        model = Enrollment if duplicate_table == "enrollments" else StudentKnowledgeMastery
        assert db.scalar(select(func.count()).select_from(model)) == 2
        if duplicate_table != "enrollments":
            assert set(
                db.execute(select(StudentKnowledgeMastery.mastery_score, StudentKnowledgeMastery.attempt_count))
            ) == {(0.2, 3), (0.8, 9)}
    assert inspect(s.engine).get_unique_constraints("enrollments", schema=s.schema) == []
    assert inspect(s.engine).get_unique_constraints("student_knowledge_mastery", schema=s.schema) == []


def async_engine(s):
    return create_async_engine(get_settings().DATABASE_URL, echo=False).execution_options(
        schema_translate_map={None: s.schema}
    )


@pytest.mark.asyncio
async def test_seed_and_api_concurrent_enrollment_share_one_row(state):
    from seed import ensure_enrollment

    s = state
    engine = async_engine(s)
    sessions = async_sessionmaker(engine, expire_on_commit=False)
    try:
        with s.sessions() as first:
            assert ensure_enrollment(first, s.student.id, s.course_id)
            async with sessions() as second:
                pending = asyncio.create_task(courses.enroll_course(s.course_id, second, s.student))
                try:
                    with pytest.raises(asyncio.TimeoutError):
                        await asyncio.wait_for(asyncio.shield(pending), timeout=0.1)
                finally:
                    first.commit()
                assert (await asyncio.wait_for(pending, timeout=5))["message"] == "already_enrolled"
        with s.sessions() as db:
            assert db.scalar(select(func.count()).select_from(Enrollment)) == 1
    finally:
        await engine.dispose()


@pytest.mark.asyncio
@pytest.mark.parametrize("existing", [False, True])
async def test_exercise_and_formal_grade_both_contribute_without_lost_update(state, existing):
    s = state
    if existing:
        with s.sessions() as db:
            db.add(
                StudentKnowledgeMastery(
                    student_id=s.student.id,
                    knowledge_unit_id=s.kp_id,
                    mastery_score=0.2,
                    attempt_count=3,
                    correct_count=1,
                )
            )
            db.commit()
    work, _ = job_task.claim(s.sessions, s.job_id)
    engine = async_engine(s)
    sessions = async_sessionmaker(engine, expire_on_commit=False)
    result = {
        "score": 16,
        "max_score": 20,
        "overall_comment": "Valid",
        "strengths": [],
        "weaknesses": [],
        "annotations": [],
        "knowledge_point_scores": {str(s.kp_id): 80},
        "source": "integration",
    }
    try:
        async with sessions() as first:
            await exercise_engine.create_attempt_and_update_mastery(
                first,
                student_id=s.student.id,
                exercise_id=s.exercise_id,
                generated_exercise_id=None,
                student_answer="A",
            )
            pending = asyncio.create_task(asyncio.to_thread(job_task.finalize, s.sessions, work, result))
            try:
                with pytest.raises(asyncio.TimeoutError):
                    await asyncio.wait_for(asyncio.shield(pending), timeout=0.1)
            finally:
                await first.commit()
            assert (await asyncio.wait_for(pending, timeout=5))["status"] == "graded"
        with s.sessions() as db:
            mastery = db.scalar(select(StudentKnowledgeMastery))
            assert mastery.attempt_count == (5 if existing else 2)
            assert mastery.correct_count == (3 if existing else 2)
            assert mastery.mastery_score == (0.548 if existing else 0.695)
            assert db.scalar(select(func.count()).select_from(ExerciseAttempt)) == 1
            assert db.scalar(select(GradingResult.score)) == 16
    finally:
        await engine.dispose()


def test_stale_identity_map_is_refreshed_before_mastery_increment(state):
    from workers.grading_task import _update_mastery_from_grading

    s = state
    with s.sessions() as db:
        db.add(
            StudentKnowledgeMastery(
                student_id=s.student.id, knowledge_unit_id=s.kp_id, mastery_score=0.5, attempt_count=0, correct_count=0
            )
        )
        db.commit()
    with s.sessions() as stale, s.sessions() as second:
        cached = stale.scalar(select(StudentKnowledgeMastery))
        assert cached.attempt_count == 0
        _update_mastery_from_grading(
            second, student_id=s.student.id, course_id=s.course_id, knowledge_point_scores={str(s.kp_id): 100}
        )
        second.commit()
        assert cached.attempt_count == 0
        _update_mastery_from_grading(
            stale, student_id=s.student.id, course_id=s.course_id, knowledge_point_scores={str(s.kp_id): 80}
        )
        stale.commit()
    with s.sessions() as db:
        mastery = db.scalar(select(StudentKnowledgeMastery))
        assert (mastery.attempt_count, mastery.correct_count, mastery.mastery_score) == (2, 2, 0.695)


@pytest.mark.asyncio
async def test_course_delete_waits_for_exercise_before_taking_child_locks(state):
    s = state
    engine = async_engine(s)
    sessions = async_sessionmaker(engine, expire_on_commit=False)
    try:
        async with sessions() as first, sessions() as second:
            await exercise_engine.create_attempt_and_update_mastery(
                first,
                student_id=s.student.id,
                exercise_id=s.exercise_id,
                generated_exercise_id=None,
                student_answer="A",
            )
            pending = asyncio.create_task(courses.delete_course(s.course_id, second, s.teacher))
            try:
                with pytest.raises(asyncio.TimeoutError):
                    await asyncio.wait_for(asyncio.shield(pending), timeout=0.1)
            finally:
                await first.commit()
            assert (await asyncio.wait_for(pending, timeout=5))["message"] == "deleted"
        with s.sessions() as db:
            assert db.get(Course, s.course_id) is None
            assert db.scalar(select(func.count()).select_from(ExerciseAttempt)) == 0
    finally:
        await engine.dispose()
