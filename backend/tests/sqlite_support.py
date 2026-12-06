"""Real relational tests without external services or on-disk fixtures."""

from sqlalchemy import create_engine, event
from sqlalchemy.orm import sessionmaker

import models  # noqa: F401
from core.database import Base


def memory_database():
    engine = create_engine("sqlite://")

    @event.listens_for(engine, "connect")
    def foreign_keys(connection, record):
        connection.execute("PRAGMA foreign_keys=ON")

    Base.metadata.create_all(engine)
    return engine, sessionmaker(engine, expire_on_commit=False)


class AsyncSessionAdapter:
    """Use real SQL/constraints for async service tests; I/O stays in memory."""

    def __init__(self, session):
        self.session = session

    def add(self, value):
        self.session.add(value)

    def get_bind(self):
        return self.session.get_bind()

    async def delete(self, value):
        self.session.delete(value)

    async def execute(self, statement):
        return self.session.execute(statement)

    async def flush(self):
        self.session.flush()

    async def refresh(self, value):
        self.session.refresh(value)

    async def commit(self):
        self.session.commit()

    async def rollback(self):
        self.session.rollback()


def seed_submission(s, *, knowledge_points=None):
    from models.assignment import Assignment, Submission, SubmissionStatus

    assignment = Assignment(
        course_id=s.a.id,
        title="20 point task",
        assignment_type="text",
        max_score=20,
        created_by=s.teacher.id,
        knowledge_points=knowledge_points or [s.ka.id],
    )
    s.db.add(assignment)
    s.db.flush()
    submission = Submission(
        assignment_id=assignment.id, student_id=s.student.id, content="Answer", status=SubmissionStatus.PENDING
    )
    s.db.add(submission)
    s.db.commit()
    return submission
