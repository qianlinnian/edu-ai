import asyncio
import json
from unittest.mock import AsyncMock

import pytest
from fastapi import HTTPException

from agent_core.agent_base import AgentConfig, GradingAgent, build_grading_dimensions
from api.routes import exercises
from api.routes import assignments
from core.normalization import normalize_bounded_score
from models.assignment import Assignment, Submission, SubmissionStatus
from workers import grading_task
from backend.tests.sqlite_support import seed_submission


@pytest.mark.parametrize(
    "maximum,kind,scores",
    [
        (200, "text", {"correctness": 120, "completeness": 50, "clarity": 30}),
        (20, "code", {"correctness": 14, "completeness": 4, "clarity": 2}),
    ],
)
def test_agent_and_worker_share_actual_point_dimensions(maximum, kind, scores):
    assignment = Assignment(max_score=maximum, assignment_type=kind, rubric=None)
    agent = GradingAgent(AgentConfig())
    agent._call_model = AsyncMock(return_value=json.dumps({"score": maximum, "dimension_scores": scores}))
    output = asyncio.run(agent.grade("Assessable answer", {"max_score": maximum, "assignment_type": kind}))
    result = grading_task._standardize_grading_payload(output, assignment=assignment, source="llm")
    assert result["score"] == maximum
    assert output["dimension_scores"] == result["dimension_scores"] == scores
    assert grading_task._build_dimension_definitions(assignment) == build_grading_dimensions(
        None, max_score=maximum, assignment_type=kind
    )


@pytest.mark.parametrize("invalid", ["95 / 100", "80%", "points: 5", "95 分", True, None])
def test_formal_score_rejects_ambiguous_or_out_of_range_values(invalid):
    with pytest.raises(ValueError):
        normalize_bounded_score(invalid, 80, strict=True)


def test_strict_score_parses_a_complete_numeric_value_not_a_prefix():
    assert normalize_bounded_score("1e2", 200, strict=True) == 100
    assert normalize_bounded_score("76 分", 80, strict=True) == 76


def test_model_numeric_string_is_parsed_once_before_worker_standardization():
    agent = GradingAgent(AgentConfig())
    agent._call_model = AsyncMock(return_value='{"score":"1e2"}')
    output = asyncio.run(agent.grade("Assessable answer", {"max_score": 200, "assignment_type": "text"}))
    result = grading_task._standardize_grading_payload(output, assignment=Assignment(max_score=200, assignment_type="text"), source="llm")
    assert output["score"] == result["score"] == 100


def test_unreadable_submission_fails_before_model_or_database_lookup(monkeypatch):
    called = AsyncMock()
    monkeypatch.setattr(grading_task.GradingAgent, "grade", called)
    monkeypatch.setattr(grading_task, "_build_grading_content", lambda submission: ("", "unreadable attachment"))
    with pytest.raises(ValueError, match="no assessable content"):
        asyncio.run(
            grading_task._grade_with_llm(
                assignment=Assignment(course_id=1, max_score=20, assignment_type="text"),
                submission=Submission(content="   ", file_path="unreadable.pdf"),
                db=object(),
            )
        )
    called.assert_not_awaited()


@pytest.mark.parametrize("state", [SubmissionStatus.SUBMITTED, SubmissionStatus.FAILED, SubmissionStatus.GRADING])
def test_a_nonpending_message_cannot_start_a_model_call(scoped_db, monkeypatch, state):
    s = scoped_db
    submission = seed_submission(s)
    submission.status = state
    s.db.commit()
    monkeypatch.setattr(grading_task, "SyncSessionLocal", s.sessions)

    def forbidden(**kwargs):
        pytest.fail("Only explicitly queued PENDING submissions may be assessed")

    monkeypatch.setattr(grading_task, "_grade_submission_content", forbidden)
    result = grading_task.grade_submission.run(submission.id)
    assert result["status"] == "not_pending"
    s.db.expire_all()
    assert s.db.get(Submission, submission.id).status == state


@pytest.mark.asyncio
async def test_blank_answer_cannot_write_attempts_or_release_solution(scoped_db):
    s = scoped_db
    with pytest.raises(HTTPException) as exc:
        await exercises.submit_attempt(
            exercises.ExerciseAttemptRequest(exercise_id=123, student_answer=" \n "), s.adapter, s.student
        )
    assert exc.value.status_code == 400


@pytest.mark.parametrize("maximum", [20, 100, 200])
def test_text_review_threshold_uses_percent_of_assignment_maximum(maximum):
    assignment = Assignment(max_score=maximum, assignment_type="text")
    assert grading_task._should_review_text_grading(
        assignment=assignment,
        submission=Submission(content="Assessable content " * 10),
        grading_payload={"score": maximum * 0.8},
    )


@pytest.mark.asyncio
async def test_teacher_can_explicitly_retry_failed_assessment(scoped_db, monkeypatch):
    s = scoped_db
    submission = seed_submission(s)
    submission.status = SubmissionStatus.FAILED
    s.db.commit()

    async def capability(*args, **kwargs):
        return type("Capability", (), {"has_grading": True})()

    monkeypatch.setattr(assignments, "get_published_course_agent_capability", capability)
    result = await assignments.enqueue_submission_grading(submission.id, s.adapter, s.teacher)
    from models.background_job import BackgroundJob
    from sqlalchemy import select
    assert result["status"] == "pending"
    assert s.db.scalar(select(BackgroundJob.target_id)) == submission.id
