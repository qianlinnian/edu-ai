from datetime import datetime, timedelta, timezone

import pytest
from sqlalchemy import func, select

from education import exercise_engine
from models.course import Enrollment
from models.exercise import ExerciseAttempt, ExercisePool, ExerciseType
from models.learning import StudentKnowledgeMastery
from seed import ensure_enrollment
from workers.grading_task import _update_mastery_from_grading
from io import StringIO
from pathlib import Path
from alembic.migration import MigrationContext
from alembic.operations import Operations
from alembic.script import ScriptDirectory


@pytest.mark.parametrize("canonical_first", [False, True])
def test_grading_alias_ids_cannot_inflate_mastery_and_canonical_score_wins(scoped_db, canonical_first):
    s = scoped_db
    pairs = [(str(s.ka.id), 80), (f"0{s.ka.id}", 100)]
    scores = dict(pairs if canonical_first else reversed(pairs))
    _update_mastery_from_grading(s.db, student_id=s.student.id, course_id=s.a.id, knowledge_point_scores=scores)
    s.db.flush()
    mastery = s.db.scalar(select(StudentKnowledgeMastery))
    assert (mastery.attempt_count, mastery.correct_count, mastery.mastery_score) == (1, 1, 0.59)


@pytest.mark.parametrize("old_time_naive", [False, True])
def test_waiting_or_skewed_assessment_does_not_move_last_assessed_time_back(old_time_naive):
    newest = datetime(2026, 12, 6, 7, 0, tzinfo=timezone.utc)
    previous = newest.replace(tzinfo=None) if old_time_naive else newest
    mastery = StudentKnowledgeMastery(mastery_score=0.5, attempt_count=1, correct_count=1, last_assessed_at=previous)
    exercise_engine.apply_mastery_update(
        mastery, score_ratio=0.8, is_correct=True, assessed_at=newest - timedelta(minutes=1)
    )
    assert mastery.last_assessed_at == newest
    assert (mastery.attempt_count, mastery.correct_count) == (2, 2)


@pytest.mark.asyncio
async def test_attempt_and_mastery_increment_roll_back_together(scoped_db):
    s = scoped_db
    exercise = ExercisePool(
        course_id=s.a.id,
        exercise_type=ExerciseType.CHOICE,
        difficulty=2,
        question="Question",
        answer="A",
        knowledge_point_ids=[s.ka.id],
    )
    s.db.add(exercise)
    s.db.commit()
    await exercise_engine.create_attempt_and_update_mastery(
        s.adapter, student_id=s.student.id, exercise_id=exercise.id, generated_exercise_id=None, student_answer="A"
    )
    s.db.rollback()
    assert s.db.scalar(select(func.count()).select_from(ExerciseAttempt)) == 0
    assert s.db.scalar(select(func.count()).select_from(StudentKnowledgeMastery)) == 0


def test_seed_enrollment_reports_new_links_without_counting_session_new(scoped_db):
    s = scoped_db
    assert ensure_enrollment(s.db, s.student.id, s.b.id) is True
    assert ensure_enrollment(s.db, s.student.id, s.b.id) is False
    assert s.db.scalar(select(func.count()).select_from(Enrollment)) == 2


def test_offline_migration_emits_database_side_guards_before_constraints():
    output = StringIO()
    context = MigrationContext.configure(dialect_name="postgresql", opts={"as_sql": True, "output_buffer": output})
    module = ScriptDirectory(str(Path(__file__).resolve().parents[1] / "alembic")).get_revision("d87a9c2f61e4").module
    with Operations.context(context):
        module.upgrade()
    sql = output.getvalue()
    assert "LOCK TABLE enrollments, student_knowledge_mastery IN ACCESS EXCLUSIVE MODE" in sql
    assert sql.count("DO $$") == 2
    assert sql.rindex("RAISE EXCEPTION") < sql.index("ADD CONSTRAINT")
