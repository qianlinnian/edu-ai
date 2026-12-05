from types import SimpleNamespace

import pytest

from api.routes import assignments, courses
from core.agent_capability import CourseAgentCapability
from models.assignment import Submission, SubmissionStatus
from models.background_job import BackgroundJob
from sqlalchemy import select
from backend.tests.sqlite_support import seed_submission
from models.user import UserRole


class FakeResult:
    def __init__(self, *, scalar=None, scalars=None):
        self._scalar = scalar
        self._scalars = scalars or []

    def scalar_one_or_none(self):
        return self._scalar

    def scalars(self):
        return self

    def all(self):
        return self._scalars


class FakeDB:
    def __init__(self, results=None):
        self.results = list(results or [])
        self.added = []
        self.executed = []
        self.rolled_back = False

    def add(self, obj):
        self.added.append(obj)

    async def execute(self, statement):
        self.executed.append(statement)
        if self.results:
            return self.results.pop(0)
        return FakeResult()

    async def flush(self):
        for index, obj in enumerate(self.added, start=1):
            if getattr(obj, "id", None) is None:
                obj.id = index

    async def commit(self):
        return None

    async def refresh(self, obj):
        if isinstance(obj, Submission) and getattr(obj, "status", None) is None:
            obj.status = SubmissionStatus.PENDING
        return None

    async def rollback(self):
        self.rolled_back = True


def make_student(user_id: int = 42):
    return SimpleNamespace(id=user_id, role=UserRole.STUDENT)


def make_teacher(user_id: int = 7):
    return SimpleNamespace(id=user_id, role=UserRole.TEACHER)


def make_assignment(*, assignment_id: int = 5, course_id: int = 3):
    return SimpleNamespace(id=assignment_id, course_id=course_id)


def make_course(*, course_id: int = 3, teacher_id: int = 7):
    return SimpleNamespace(id=course_id, teacher_id=teacher_id)


def make_capability(*, course_id: int, has_grading: bool):
    return CourseAgentCapability(
        course_id=course_id,
        agent_id=1,
        workflow_id=2,
        enabled_node_types=("input_node", "llm_node", "output_node"),
        can_chat=True,
        has_rag=False,
        has_grading=has_grading,
        has_analytics=False,
        has_exercise=False,
    )


@pytest.mark.asyncio
@pytest.mark.parametrize("enabled", [False, True])
async def test_submission_and_durable_grading_intent_match_capability(scoped_db, monkeypatch, enabled):
    s = scoped_db
    seed = seed_submission(s)

    async def capability(db, *, course_id):
        return make_capability(course_id=course_id, has_grading=enabled)

    monkeypatch.setattr(assignments, "get_published_course_agent_capability", capability)
    result = await assignments.submit_assignment(seed.assignment_id, "answer", None, s.adapter, s.student)
    job = s.db.scalar(select(BackgroundJob))
    assert result["grading_enabled"] is enabled
    assert result["status"] == ("pending" if enabled else "submitted")
    if enabled:
        assert job.target_id == result["id"] and job.course_id == s.a.id and job.state == "queued"
    else:
        assert job is None


@pytest.mark.asyncio
async def test_teacher_explicitly_queues_a_submitted_submission(scoped_db, monkeypatch):
    s = scoped_db
    submission = seed_submission(s)
    submission.status = SubmissionStatus.SUBMITTED
    s.db.commit()

    async def capability(db, *, course_id):
        return make_capability(course_id=course_id, has_grading=True)

    monkeypatch.setattr(assignments, "get_published_course_agent_capability", capability)
    result = await assignments.enqueue_submission_grading(submission.id, s.adapter, s.teacher)
    assert result["status"] == "pending"
    assert s.db.scalar(select(BackgroundJob.target_id)) == submission.id


@pytest.mark.asyncio
async def test_delete_course_removes_chat_records_before_agents(monkeypatch):
    db = FakeDB(
        results=[
            FakeResult(scalar=make_course(course_id=3, teacher_id=7)),
            FakeResult(scalars=[]),    # resources
            FakeResult(scalars=[]),    # assignment ids
            FakeResult(scalars=[]),    # pool ids
            FakeResult(scalars=[]),    # generated ids
            FakeResult(scalars=[]),    # knowledge ids
            FakeResult(scalars=[91]),  # agent ids
            FakeResult(scalars=[201]), # session ids
        ]
    )

    async def fake_get_course(db, course_id, **kwargs):
        return make_course(course_id=course_id, teacher_id=7)

    monkeypatch.setattr(courses, "get_course_or_404", fake_get_course)
    monkeypatch.setattr(courses, "ensure_course_manager", lambda *, course, user: None)
    monkeypatch.setattr(courses, "remove_object", lambda object_name: None)

    result = await courses.delete_course(course_id=3, db=db, user=make_teacher())

    sql = [str(statement) for statement in db.executed]
    chat_message_index = next(i for i, item in enumerate(sql) if "DELETE FROM chat_messages" in item)
    chat_session_index = next(i for i, item in enumerate(sql) if "DELETE FROM chat_sessions" in item)
    agent_index = next(i for i, item in enumerate(sql) if "DELETE FROM agent_instances" in item)

    assert chat_message_index < chat_session_index < agent_index
    assert result["message"] == "deleted"
