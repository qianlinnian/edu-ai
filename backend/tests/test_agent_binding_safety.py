from pathlib import Path
import runpy

from fastapi import HTTPException
from pydantic import ValidationError
import pytest
from sqlalchemy import func, select

from api.routes import agents, chat, courses
from backend.tests.sqlite_support import AsyncSessionAdapter
from models.agent import AgentInstance, AgentWorkflow
from models.chat import ChatMessage, ChatSession
from models.user import User, UserRole


def draft(s, course_id=None):
    row = AgentInstance(
        course_id=course_id or s.a.id,
        name="Draft",
        system_prompt="Helpful",
        config={"workflow_mode": "draft"},
        tools=[],
        llm_provider="dashscope",
        llm_model="qwen-max",
        created_by=s.teacher.id,
        is_active=False,
    )
    s.db.add(row)
    s.db.commit()
    return row


def test_explicit_null_course_is_rejected_but_omission_is_allowed():
    with pytest.raises(ValidationError, match="course_id cannot be null"):
        agents.AgentInstanceUpdate(course_id=None)
    assert "course_id" not in agents.AgentInstanceUpdate(name="Updated").model_dump(exclude_unset=True)


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "history",
    ["active_workflow", "inactive_workflow", "active_session", "inactive_session", "active_agent", "published_config"],
)
async def test_only_empty_drafts_may_move_without_exposing_source_history(scoped_db, history):
    s = scoped_db
    row = draft(s)
    if "workflow" in history:
        s.db.add(
            AgentWorkflow(
                agent_id=row.id,
                name="Source workflow",
                workflow_dag={"source_marker": "source course"},
                is_active=history == "active_workflow",
            )
        )
    elif "session" in history:
        s.db.add(
            ChatSession(
                agent_id=row.id,
                course_id=s.a.id,
                user_id=s.student.id,
                title="Source conversation",
                is_active=history == "active_session",
            )
        )
    elif history == "active_agent":
        row.is_active = True
    else:
        row.config = {"workflow_mode": "langgraph", "workflow_dag": {"source_marker": "source course"}}
    s.db.commit()
    with pytest.raises(HTTPException) as exc:
        await agents.update_agent(row.id, agents.AgentInstanceUpdate(course_id=s.b.id), s.adapter, s.teacher)
    assert exc.value.status_code == 409
    s.db.rollback()
    assert s.db.get(AgentInstance, row.id).course_id == s.a.id
    if "workflow" in history:
        assert s.db.scalar(select(AgentWorkflow.workflow_dag)) == {"source_marker": "source course"}
    elif "session" in history:
        assert s.db.scalar(select(ChatSession.title)) == "Source conversation"


@pytest.mark.asyncio
async def test_empty_draft_can_move_but_historical_duplicates_can_still_be_edited(scoped_db):
    s = scoped_db
    row = draft(s)
    moved = await agents.update_agent(row.id, agents.AgentInstanceUpdate(course_id=s.b.id), s.adapter, s.teacher)
    assert moved.course_id == s.b.id and moved.config["workflow_mode"] == "draft" and not moved.is_active
    other = draft(s, s.b.id)
    moved.is_active = other.is_active = True
    s.db.commit()
    await agents.update_agent(
        moved.id, agents.AgentInstanceUpdate(course_id=s.b.id, name="Updated"), s.adapter, s.teacher
    )
    assert s.db.scalar(select(func.count()).select_from(AgentInstance)) == 2
    assert s.db.get(AgentInstance, other.id).is_active


@pytest.mark.asyncio
@pytest.mark.parametrize("owned_source", [True, False])
async def test_rebind_requires_both_courses_management_permission(scoped_db, owned_source):
    s = scoped_db
    row = draft(s)
    other_teacher = User(
        username="other-teacher",
        email="other@example.invalid",
        full_name="Other",
        role=UserRole.TEACHER,
        hashed_password="unused-test-value",
    )
    s.db.add(other_teacher)
    s.db.flush()
    (s.b if owned_source else s.a).teacher_id = other_teacher.id
    s.db.commit()
    with pytest.raises(HTTPException) as exc:
        await agents.update_agent(row.id, agents.AgentInstanceUpdate(course_id=s.b.id), s.adapter, s.teacher)
    assert exc.value.status_code == 403
    s.db.rollback()
    assert s.db.get(AgentInstance, row.id).course_id == s.a.id


@pytest.mark.asyncio
async def test_nonstreaming_model_failure_preserves_accepted_turn_and_releases_prep_transaction(scoped_db, monkeypatch):
    s = scoped_db
    row = draft(s)
    row.is_active, row.config = True, {}
    s.db.commit()

    class FailingModel:
        async def chat(self, **kwargs):
            assert not s.db.in_transaction()
            raise TimeoutError("model unavailable")

    monkeypatch.setattr(chat, "create_chat_agent", lambda *args, **kwargs: FailingModel())
    with pytest.raises(TimeoutError):
        await chat.send_message(
            chat.ChatRequest(agent_id=row.id, course_id=s.a.id, message="Question"), s.adapter, s.student
        )
    s.db.rollback()
    assert s.db.scalar(select(func.count()).select_from(ChatSession)) == 1
    assert list(s.db.execute(select(ChatMessage.role, ChatMessage.content))) == [("user", "Question")]


def test_retired_fixture_loader_exits_before_touching_database(capsys):
    with pytest.raises(SystemExit) as exc:
        runpy.run_path(str(Path(__file__).resolve().parents[1] / "script" / "init_test_data.py"), run_name="__main__")
    assert exc.value.code == 2
    assert "retired" in capsys.readouterr().err


@pytest.mark.asyncio
@pytest.mark.parametrize("deleted", ["course", "session"])
async def test_reply_after_deletion_is_404_without_orphan_messages(scoped_db, monkeypatch, deleted):
    s = scoped_db
    row = draft(s)
    row.is_active, row.config = True, {}
    s.db.commit()

    class DeletingModel:
        async def chat(self, **kwargs):
            with s.sessions() as db:
                adapter = AsyncSessionAdapter(db)
                if deleted == "course":
                    await courses.delete_course(s.a.id, adapter, s.teacher)
                else:
                    session_id = db.scalar(select(ChatSession.id))
                    await chat.delete_session(session_id, adapter, s.student)
                    db.commit()
            return "Late reply"

    monkeypatch.setattr(chat, "create_chat_agent", lambda *args, **kwargs: DeletingModel())
    with pytest.raises(HTTPException) as exc:
        await chat.send_message(
            chat.ChatRequest(agent_id=row.id, course_id=s.a.id, message="Question"), s.adapter, s.student
        )
    assert exc.value.status_code == 404
    s.db.rollback()
    assert s.db.scalar(select(func.count()).select_from(ChatSession)) == 0
    assert s.db.scalar(select(func.count()).select_from(ChatMessage)) == 0
