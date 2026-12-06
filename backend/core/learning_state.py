"""Conflict-safe initialization; callers keep updates in their business transaction."""

from sqlalchemy import select
from sqlalchemy.dialects.postgresql import insert as pg_insert
from sqlalchemy.dialects.sqlite import insert as sqlite_insert

from models.course import Enrollment
from models.learning import StudentKnowledgeMastery


def conflict_safe_insert(db, model, *, columns, **values):
    dialect = db.get_bind().dialect.name
    if dialect not in {"postgresql", "sqlite"}:
        raise ValueError("Learning state requires PostgreSQL or SQLite")
    insert = pg_insert if dialect == "postgresql" else sqlite_insert
    return insert(model).values(**values).on_conflict_do_nothing(index_elements=columns)


def enrollment_insert(db, *, student_id, course_id):
    return conflict_safe_insert(
        db, Enrollment, columns=["student_id", "course_id"], student_id=student_id, course_id=course_id
    ).returning(Enrollment.id)


def mastery_insert(db, *, student_id, knowledge_unit_id, initial_score):
    return conflict_safe_insert(
        db,
        StudentKnowledgeMastery,
        columns=["student_id", "knowledge_unit_id"],
        student_id=student_id,
        knowledge_unit_id=knowledge_unit_id,
        mastery_score=initial_score,
        attempt_count=0,
        correct_count=0,
    )


def mastery_lock(*, student_id, knowledge_unit_id):
    return (
        select(StudentKnowledgeMastery)
        .where(
            StudentKnowledgeMastery.student_id == student_id,
            StudentKnowledgeMastery.knowledge_unit_id == knowledge_unit_id,
        )
        .with_for_update()
        .execution_options(populate_existing=True)
    )


def lock_mastery(db, *, student_id, knowledge_unit_id, initial_score=0.5):
    db.execute(
        mastery_insert(db, student_id=student_id, knowledge_unit_id=knowledge_unit_id, initial_score=initial_score)
    )
    return db.execute(mastery_lock(student_id=student_id, knowledge_unit_id=knowledge_unit_id)).scalar_one()


async def lock_mastery_async(db, *, student_id, knowledge_unit_id, initial_score=0.5):
    await db.execute(
        mastery_insert(db, student_id=student_id, knowledge_unit_id=knowledge_unit_id, initial_score=initial_score)
    )
    return (await db.execute(mastery_lock(student_id=student_id, knowledge_unit_id=knowledge_unit_id))).scalar_one()
