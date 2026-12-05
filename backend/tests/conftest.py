from types import SimpleNamespace

import pytest

from models.course import Course, Enrollment, KnowledgeUnit
from models.user import User, UserRole
from backend.tests.sqlite_support import AsyncSessionAdapter, memory_database


@pytest.fixture
def scoped_db():
    engine, sessions = memory_database()
    with sessions() as db:
        teacher = User(
            username="teacher",
            email="teacher@example.invalid",
            full_name="Teacher",
            role=UserRole.TEACHER,
            hashed_password="unused-test-value",
        )
        student = User(
            username="student",
            email="student@example.invalid",
            full_name="Student",
            role=UserRole.STUDENT,
            hashed_password="unused-test-value",
        )
        db.add_all([teacher, student])
        db.flush()
        a = Course(name="A", code="A", domain="cs", teacher_id=teacher.id)
        b = Course(name="B", code="B", domain="cs", teacher_id=teacher.id)
        db.add_all([a, b])
        db.flush()
        ka = KnowledgeUnit(course_id=a.id, name="A concept", domain="cs")
        kb = KnowledgeUnit(course_id=b.id, name="B concept", domain="cs")
        db.add_all([ka, kb, Enrollment(student_id=student.id, course_id=a.id)])
        db.commit()
        yield SimpleNamespace(
            db=db,
            adapter=AsyncSessionAdapter(db),
            sessions=sessions,
            teacher=teacher,
            student=student,
            a=a,
            b=b,
            ka=ka,
            kb=kb,
        )
    engine.dispose()


