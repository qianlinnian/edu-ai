from types import SimpleNamespace

import pytest
from fastapi import HTTPException
from sqlalchemy.exc import IntegrityError
from sqlalchemy import select
from models.course import Enrollment

from api.routes import auth, courses
from models.user import UserRole


class FakeResult:
    def __init__(self, scalar=None):
        self._scalar = scalar

    def scalar_one_or_none(self):
        return self._scalar


class FakeDB:
    def __init__(self, results=None):
        self.results = list(results or [])
        self.added = []
        self.deleted = []
        self.flushed = False
        self.committed = False
        self.refreshed = []

    def add(self, obj):
        self.added.append(obj)

    async def execute(self, statement):
        if self.results:
            return self.results.pop(0)
        return FakeResult()

    async def flush(self):
        self.flushed = True
        for index, obj in enumerate(self.added, start=1):
            if getattr(obj, "id", None) is None:
                obj.id = index

    async def commit(self):
        self.committed = True

    async def refresh(self, obj):
        self.refreshed.append(obj)

    async def delete(self, obj):
        self.deleted.append(obj)

    async def rollback(self):
        self.rolled_back = True


def make_teacher(user_id: int = 7):
    return SimpleNamespace(id=user_id, role=UserRole.TEACHER)


def make_student(user_id: int = 21):
    return SimpleNamespace(id=user_id, role=UserRole.STUDENT)


@pytest.mark.asyncio
async def test_register_commits_before_returning():
    db = FakeDB(results=[FakeResult(scalar=None)])
    payload = auth.UserRegister(
        username="commit_user",
        email="commit_user@test.com",
        password="password123",
        full_name="Commit User",
        role=UserRole.STUDENT,
    )

    result = await auth.register(data=payload, db=db)

    assert db.flushed is True
    assert db.committed is True
    assert db.refreshed
    assert result.username == "commit_user"


@pytest.mark.asyncio
async def test_create_course_commits_before_returning():
    db = FakeDB()
    payload = courses.CourseCreate(
        name="Integration Course",
        code="INT-101",
        description="integration",
        domain="testing",
    )

    result = await courses.create_course(data=payload, db=db, user=make_teacher())

    assert db.flushed is True
    assert db.committed is True
    assert db.refreshed
    assert result.name == "Integration Course"


class DuplicateCourseDB(FakeDB):
    async def flush(self):
        raise IntegrityError("insert into courses", {}, Exception("duplicate key value violates unique constraint courses_code_key"))


@pytest.mark.asyncio
async def test_create_course_returns_409_for_duplicate_code():
    db = DuplicateCourseDB()
    payload = courses.CourseCreate(
        name="Duplicate Course",
        code="INT-101",
        description="duplicate",
        domain="testing",
    )

    with pytest.raises(HTTPException) as exc:
        await courses.create_course(data=payload, db=db, user=make_teacher())

    assert exc.value.status_code == 409
    assert "课程代码已存在" in exc.value.detail


@pytest.mark.asyncio
async def test_update_course_returns_409_for_duplicate_code(monkeypatch):
    db = DuplicateCourseDB()
    course = SimpleNamespace(id=9, teacher_id=7, name="Old", code="OLD-101", description="old", domain="testing")
    payload = courses.CourseCreate(
        name="Updated",
        code="INT-101",
        description="duplicate",
        domain="testing",
    )

    async def fake_get_course_or_404(*args, **kwargs):
        return course

    monkeypatch.setattr(courses, "get_course_or_404", fake_get_course_or_404)

    with pytest.raises(HTTPException) as exc:
        await courses.update_course(course_id=9, data=payload, db=db, user=make_teacher())

    assert exc.value.status_code == 409
    assert "课程代码已存在" in exc.value.detail


@pytest.mark.asyncio
async def test_enroll_course_commits_before_returning(scoped_db):
    s = scoped_db
    result = await courses.enroll_course(s.b.id, s.adapter, s.student)
    assert result == {"message": "enrolled"}
    assert not s.db.in_transaction()
    with s.sessions() as reader:
        assert reader.scalar(select(Enrollment.id).where(
            Enrollment.student_id == s.student.id, Enrollment.course_id == s.b.id)) is not None
    assert (await courses.enroll_course(s.b.id, s.adapter, s.student))["message"] == "already_enrolled"


@pytest.mark.asyncio
async def test_unenroll_course_commits_before_returning(scoped_db):
    s = scoped_db
    result = await courses.unenroll_course(s.a.id, s.adapter, s.student)
    assert result == {"message": "unenrolled"}
    assert not s.db.in_transaction()
    with s.sessions() as reader:
        assert reader.scalar(select(Enrollment.id).where(
            Enrollment.student_id == s.student.id, Enrollment.course_id == s.a.id)) is None
    with pytest.raises(HTTPException) as exc:
        await courses.unenroll_course(s.a.id, s.adapter, s.student)
    assert exc.value.status_code == 404
