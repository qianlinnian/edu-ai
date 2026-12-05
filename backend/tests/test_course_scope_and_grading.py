
from types import SimpleNamespace

import pytest
from fastapi import HTTPException
from sqlalchemy import func, select

from api.routes import assignments, courses, exercises
from education import exercise_engine
from models.assignment import Assignment, GradingResult, Submission, SubmissionStatus
from models.exercise import ExerciseType, GeneratedExercise
from models.learning import StudentKnowledgeMastery
from workers import grading_task
from backend.tests.sqlite_support import seed_submission


@pytest.mark.asyncio
async def test_cross_course_generation_cannot_create_questions_or_mastery(scoped_db):
    s = scoped_db
    with pytest.raises(ValueError, match="current course"):
        await exercise_engine.generate_targeted_exercises(
            s.adapter,
            student_id=s.student.id,
            course_id=s.a.id,
            knowledge_point_ids=[s.kb.id],
            exercise_type=ExerciseType.CHOICE,
            difficulty=2,
            count=1,
            use_llm=False,
        )
    assert s.db.scalar(select(func.count()).select_from(GeneratedExercise)) == 0
    assert s.db.scalar(select(func.count()).select_from(StudentKnowledgeMastery)) == 0


@pytest.mark.asyncio
async def test_cross_course_generation_api_returns_bad_request(scoped_db, monkeypatch):
    s = scoped_db

    async def capability(*args, **kwargs):
        return SimpleNamespace(has_exercise=True)

    monkeypatch.setattr(exercises, "get_published_course_agent_capability", capability)
    with pytest.raises(HTTPException) as exc:
        await exercises.generate_exercises(
            exercises.ExerciseGenRequest(
                course_id=s.a.id,
                knowledge_point_ids=[s.kb.id],
                count=1,
                use_llm=False,
            ),
            s.adapter,
            s.student,
        )
    assert exc.value.status_code == 400


@pytest.mark.asyncio
async def test_parent_knowledge_and_assignment_references_stay_in_course(scoped_db):
    s = scoped_db
    with pytest.raises(HTTPException) as parent_error:
        await courses.create_knowledge_unit(
            s.a.id,
            courses.KnowledgeUnitCreate(
                name="Foreign child",
                domain="cs",
                parent_id=s.kb.id,
            ),
            s.adapter,
            s.teacher,
        )
    assert parent_error.value.status_code == 400
    with pytest.raises(HTTPException) as assignment_error:
        await assignments.create_assignment(
            assignments.AssignmentCreate(
                course_id=s.a.id,
                title="Foreign grading",
                knowledge_points=[s.kb.id],
            ),
            s.adapter,
            s.teacher,
        )
    assert assignment_error.value.status_code == 400
    assert s.db.scalar(select(func.count()).select_from(Assignment)) == 0


@pytest.mark.asyncio
async def test_legacy_corrupt_exercise_cannot_write_foreign_mastery(scoped_db):
    s = scoped_db
    generated = GeneratedExercise(
        student_id=s.student.id,
        course_id=s.a.id,
        exercise_type=ExerciseType.CHOICE,
        question="Legacy question",
        answer="A",
        target_knowledge_points=[s.kb.id],
    )
    s.db.add(generated)
    s.db.flush()
    await exercise_engine.create_attempt_and_update_mastery(
        s.adapter,
        student_id=s.student.id,
        exercise_id=None,
        generated_exercise_id=generated.id,
        student_answer="A",
    )
    assert s.db.scalar(select(func.count()).select_from(StudentKnowledgeMastery)) == 0


@pytest.mark.asyncio
async def test_model_generated_knowledge_ids_are_restricted_to_requested_context(scoped_db, monkeypatch):
    s = scoped_db

    async def generated(*args, **kwargs):
        return [
            {
                "question": "Question",
                "options": None,
                "answer": "Answer",
                "explanation": "Explanation",
                "knowledge_point_ids": [s.kb.id],
                "difficulty": 2,
            }
        ]

    monkeypatch.setattr(exercise_engine, "_generate_exercises_with_llm", generated)
    result = await exercise_engine.generate_targeted_exercises(
        s.adapter,
        student_id=s.student.id,
        course_id=s.a.id,
        knowledge_point_ids=[s.ka.id],
        exercise_type=ExerciseType.SHORT_ANSWER,
        difficulty=2,
        count=1,
    )
    stored = s.db.get(GeneratedExercise, result["exercises"][0]["id"])
    assert stored.target_knowledge_points == [s.ka.id]


@pytest.mark.asyncio
async def test_solutions_are_released_only_after_an_authorized_attempt(scoped_db):
    s = scoped_db
    result = await exercise_engine.generate_targeted_exercises(
        s.adapter,
        student_id=s.student.id,
        course_id=s.a.id,
        knowledge_point_ids=[s.ka.id],
        exercise_type=ExerciseType.CHOICE,
        difficulty=2,
        count=1,
        use_llm=False,
    )
    question = result["exercises"][0]
    assert "answer" not in question and "explanation" not in question
    answer = await exercises.submit_attempt(
        exercises.ExerciseAttemptRequest(
            generated_exercise_id=question["id"],
            student_answer="A",
        ),
        s.adapter,
        s.student,
    )
    assert answer["correct_answer"] == "A" and answer["explanation"]


def test_duplicate_grading_does_not_overwrite_score_or_reapply_mastery(scoped_db, monkeypatch):
    s = scoped_db
    submission = seed_submission(s)
    calls = []
    monkeypatch.setattr(grading_task, "SyncSessionLocal", s.sessions)

    def grade(**kwargs):
        calls.append(1)
        return {
            "score": 16,
            "max_score": 20,
            "overall_comment": "Valid grade",
            "strengths": [],
            "weaknesses": [],
            "annotations": [],
            "knowledge_point_scores": {str(s.ka.id): 80},
            "source": "llm",
        }

    monkeypatch.setattr(grading_task, "_grade_submission_content", grade)
    assert grading_task.grade_submission.run(submission.id)["status"] == "graded"
    assert grading_task.grade_submission.run(submission.id)["status"] == "already_graded"
    s.db.expire_all()
    assert len(calls) == 1
    assert s.db.scalar(select(GradingResult.score)) == 16
    assert s.db.scalar(select(StudentKnowledgeMastery.attempt_count)) == 1


def test_failed_model_call_never_persists_a_guessed_grade(scoped_db, monkeypatch):
    s = scoped_db
    submission = seed_submission(s)
    monkeypatch.setattr(grading_task, "SyncSessionLocal", s.sessions)

    def fail(**kwargs):
        raise TimeoutError("private model diagnostic")

    monkeypatch.setattr(grading_task, "_grade_submission_content", fail)
    result = grading_task.grade_submission.run(submission.id)
    s.db.expire_all()
    assert result["status"] == "queued" and "private" not in str(result)
    assert s.db.get(Submission, submission.id).status == SubmissionStatus.PENDING
    assert s.db.scalar(select(func.count()).select_from(GradingResult)) == 0
    assert s.db.scalar(select(func.count()).select_from(StudentKnowledgeMastery)) == 0


def test_legacy_foreign_assignment_scores_cannot_write_mastery(scoped_db):
    s = scoped_db
    grading_task._update_mastery_from_grading(
        s.db, student_id=s.student.id, course_id=s.a.id, knowledge_point_scores={str(s.kb.id): 100}
    )
    assert s.db.scalar(select(func.count()).select_from(StudentKnowledgeMastery)) == 0
