import asyncio
import os
from types import SimpleNamespace

from fastapi import HTTPException
import pytest
from sqlalchemy import func, select, text
from sqlalchemy.ext.asyncio import async_sessionmaker

from backend.integration.test_learning_concurrency import legacy_state as legacy_state, state as state, async_engine
from api.routes import agents, chat, courses
from models.agent import AgentInstance, AgentWorkflow
from models.chat import ChatMessage, ChatSession
from models.course import Course
from models.user import User, UserRole

pytestmark = [
    pytest.mark.usefixtures("state"),
    pytest.mark.skipif(os.environ.get("EDUAI_TEST_POSTGRES") != "1", reason="Explicit PostgreSQL opt-in required"),
]


@pytest.fixture
def bindings(state):
    s = state
    with s.sessions() as db:
        b = Course(name="B", code="B", domain="test", teacher_id=s.teacher.id)
        c = Course(name="C", code="C", domain="test", teacher_id=s.teacher.id)
        db.add_all([b, c])
        db.flush()

        def draft(course_id):
            return AgentInstance(
                course_id=course_id,
                name="Draft",
                system_prompt="Helpful",
                tools=[],
                config={"workflow_mode": "draft"},
                llm_provider="dashscope",
                llm_model="qwen-max",
                created_by=s.teacher.id,
                is_active=False,
            )

        a_agent, b_agent = draft(s.course_id), draft(b.id)
        db.add_all([a_agent, b_agent])
        db.flush()
        s.b_id, s.c_id, s.a_agent_id, s.b_agent_id = b.id, c.id, a_agent.id, b_agent.id
        db.commit()
    return s


async def race(first_db, operation_one, operation_two, *, expected_status=409, expected_detail=None):
    entered, release = asyncio.Event(), asyncio.Event()
    commit = first_db.commit

    async def delayed_commit():
        entered.set()
        await release.wait()
        await commit()

    first_db.commit = delayed_commit
    first = asyncio.create_task(operation_one())
    second = None
    try:
        try:
            await asyncio.wait_for(entered.wait(), timeout=5)
        except asyncio.TimeoutError:
            if first.done():
                first.result()  # Expose a validation/SQL failure before the barrier.
            raise
        second = asyncio.create_task(operation_two())
        with pytest.raises(asyncio.TimeoutError):
            await asyncio.wait_for(asyncio.shield(second), timeout=0.1)
        release.set()
        result = await asyncio.wait_for(first, timeout=5)
        if expected_status is None:
            return result, await asyncio.wait_for(second, timeout=5)
        with pytest.raises(HTTPException) as exc:
            await asyncio.wait_for(second, timeout=5)
        assert exc.value.status_code == expected_status
        if expected_detail:
            assert expected_detail in exc.value.detail
        return result, None
    finally:
        release.set()
        await asyncio.gather(*[task for task in (first, second) if task is not None], return_exceptions=True)


@pytest.mark.asyncio
@pytest.mark.parametrize("operations", ["create/create", "create/rebind", "rebind/create", "rebind/rebind"])
async def test_competing_bindings_cannot_create_another_course_agent(bindings, operations):
    s = bindings
    engine = async_engine(s)
    sessions = async_sessionmaker(engine, expire_on_commit=False)
    try:
        async with sessions() as first, sessions() as second:

            def operation(db, kind, agent_id):
                if kind == "create":
                    return agents.create_agent(
                        agents.AgentInstanceCreate(course_id=s.c_id, name="New", system_prompt="Helpful"), db, s.teacher
                    )
                return agents.update_agent(agent_id, agents.AgentInstanceUpdate(course_id=s.c_id), db, s.teacher)

            one, two = operations.split("/")
            await race(first, lambda: operation(first, one, s.a_agent_id), lambda: operation(second, two, s.b_agent_id))
        with s.sessions() as db:
            assert (
                db.scalar(select(func.count()).select_from(AgentInstance).where(AgentInstance.course_id == s.c_id)) == 1
            )
    finally:
        await engine.dispose()


@pytest.mark.asyncio
async def test_same_agent_stale_source_is_rejected_instead_of_moving_twice(bindings):
    s = bindings
    with s.sessions() as db:
        db.delete(db.get(AgentInstance, s.b_agent_id))
        db.commit()
    engine = async_engine(s)
    sessions = async_sessionmaker(engine, expire_on_commit=False)
    try:
        async with sessions() as first, sessions() as second:
            await race(
                first,
                lambda: agents.update_agent(
                    s.a_agent_id, agents.AgentInstanceUpdate(course_id=s.b_id), first, s.teacher
                ),
                lambda: agents.update_agent(
                    s.a_agent_id, agents.AgentInstanceUpdate(course_id=s.c_id), second, s.teacher
                ),
                expected_detail="changed concurrently",
            )
        with s.sessions() as db:
            assert db.get(AgentInstance, s.a_agent_id).course_id == s.b_id
    finally:
        await engine.dispose()


@pytest.mark.asyncio
@pytest.mark.parametrize("delete_target", [False, True])
async def test_delete_course_serializes_with_rebinding(bindings, delete_target):
    s = bindings
    engine = async_engine(s)
    sessions = async_sessionmaker(engine, expire_on_commit=False)
    try:
        async with sessions() as first, sessions() as second:
            _, deleted = await race(
                first,
                lambda: agents.update_agent(
                    s.a_agent_id, agents.AgentInstanceUpdate(course_id=s.c_id), first, s.teacher
                ),
                lambda: courses.delete_course(s.c_id if delete_target else s.course_id, second, s.teacher),
                expected_status=None,
            )
            assert deleted["message"] == "deleted"
        with s.sessions() as db:
            moved = db.get(AgentInstance, s.a_agent_id)
            assert moved is None if delete_target else moved.course_id == s.c_id
    finally:
        await engine.dispose()


@pytest.mark.asyncio
async def test_old_course_chat_refreshes_binding_after_waiting_for_rebind(bindings):
    s = bindings
    engine = async_engine(s)
    sessions = async_sessionmaker(engine, expire_on_commit=False)
    try:
        async with sessions() as first, sessions() as second:
            await race(
                first,
                lambda: agents.update_agent(
                    s.a_agent_id, agents.AgentInstanceUpdate(course_id=s.c_id), first, s.teacher
                ),
                lambda: chat.send_message(
                    chat.ChatRequest(agent_id=s.a_agent_id, course_id=s.course_id, message="Old course"),
                    second,
                    s.teacher,
                ),
                expected_status=400,
                expected_detail="does not belong",
            )
        with s.sessions() as db:
            assert db.scalar(select(func.count()).select_from(ChatSession)) == 0
    finally:
        await engine.dispose()


def activate_for_chat(s):
    with s.sessions() as db:
        row = db.get(AgentInstance, s.a_agent_id)
        row.is_active, row.config = True, {}
        db.commit()


@pytest.mark.asyncio
async def test_model_waiting_does_not_hold_course_or_agent_locks(bindings, monkeypatch):
    s = bindings
    activate_for_chat(s)
    entered, release = asyncio.Event(), asyncio.Event()

    class WaitingModel:
        async def chat(self, **kwargs):
            entered.set()
            await release.wait()
            return "Answer"

    monkeypatch.setattr(chat, "create_chat_agent", lambda *args, **kwargs: WaitingModel())
    engine = async_engine(s)
    sessions = async_sessionmaker(engine, expire_on_commit=False)
    pending = None
    try:
        async with sessions() as first, sessions() as second:
            pending = asyncio.create_task(
                chat.send_message(
                    chat.ChatRequest(agent_id=s.a_agent_id, course_id=s.course_id, message="Question"), first, s.teacher
                )
            )
            await asyncio.wait_for(entered.wait(), timeout=5)
            assert not first.in_transaction()
            await second.execute(text("SET LOCAL lock_timeout = '500ms'"))
            await second.execute(select(Course).where(Course.id == s.course_id).with_for_update())
            await second.execute(select(AgentInstance).where(AgentInstance.id == s.a_agent_id).with_for_update())
            await second.commit()
            release.set()
            assert (await asyncio.wait_for(pending, timeout=5))["message"].content == "Answer"
            await first.commit()
        with s.sessions() as db:
            assert list(db.scalars(select(ChatMessage.role).order_by(ChatMessage.id))) == ["user", "assistant"]
    finally:
        release.set()
        if pending is not None:
            await asyncio.gather(pending, return_exceptions=True)
        await engine.dispose()


@pytest.mark.asyncio
async def test_first_chat_preparation_blocks_course_delete_until_commit(bindings):
    s = bindings
    activate_for_chat(s)
    engine = async_engine(s)
    sessions = async_sessionmaker(engine, expire_on_commit=False)
    try:
        async with sessions() as first, sessions() as second:
            await chat._prepare_chat(
                data=chat.ChatRequest(agent_id=s.a_agent_id, course_id=s.course_id, message="Question"),
                db=first,
                user=s.teacher,
            )
            pending = asyncio.create_task(courses.delete_course(s.course_id, second, s.teacher))
            try:
                with pytest.raises(asyncio.TimeoutError):
                    await asyncio.wait_for(asyncio.shield(pending), timeout=0.1)
            finally:
                await first.commit()
            assert (await asyncio.wait_for(pending, timeout=5))["message"] == "deleted"
        with s.sessions() as db:
            assert db.scalar(select(func.count()).select_from(ChatSession)) == 0
    finally:
        await engine.dispose()


def workflow_payload(agent_id):
    return agents.AgentWorkflowCreate(
        agent_id=agent_id,
        name="Workflow",
        workflow_dag={
            "nodes": [
                {"id": "in", "data": {"nodeType": "input_node"}},
                {"id": "model", "data": {"nodeType": "llm_node", "model": "qwen-max"}},
                {"id": "out", "data": {"nodeType": "output_node"}},
            ],
            "edges": [{"source": "in", "target": "model"}, {"source": "model", "target": "out"}],
        },
    )


@pytest.mark.asyncio
async def test_workflow_creation_before_rebind_preserves_source_content(bindings):
    s = bindings
    engine = async_engine(s)
    sessions = async_sessionmaker(engine, expire_on_commit=False)
    try:
        async with sessions() as first, sessions() as second:
            await race(
                first,
                lambda: agents.create_workflow(workflow_payload(s.a_agent_id), first, s.teacher),
                lambda: agents.update_agent(
                    s.a_agent_id, agents.AgentInstanceUpdate(course_id=s.c_id), second, s.teacher
                ),
                expected_detail="empty inactive draft",
            )
        with s.sessions() as db:
            assert db.get(AgentInstance, s.a_agent_id).course_id == s.course_id
            assert db.scalar(select(func.count()).select_from(AgentWorkflow)) == 1
    finally:
        await engine.dispose()


@pytest.mark.asyncio
async def test_rebind_before_workflow_creation_rechecks_destination_permission(bindings):
    s = bindings
    with s.sessions() as db:
        teacher = User(
            username="other",
            email="other@example.invalid",
            full_name="Other",
            role=UserRole.TEACHER,
            hashed_password="unused-test-value",
        )
        db.add(teacher)
        db.flush()
        db.get(Course, s.c_id).teacher_id = teacher.id
        db.commit()
    admin = SimpleNamespace(id=s.teacher.id, role=UserRole.ADMIN)
    engine = async_engine(s)
    sessions = async_sessionmaker(engine, expire_on_commit=False)
    try:
        async with sessions() as first, sessions() as second:
            await race(
                first,
                lambda: agents.update_agent(s.a_agent_id, agents.AgentInstanceUpdate(course_id=s.c_id), first, admin),
                lambda: agents.create_workflow(workflow_payload(s.a_agent_id), second, s.teacher),
                expected_status=403,
            )
        with s.sessions() as db:
            assert db.get(AgentInstance, s.a_agent_id).course_id == s.c_id
            assert db.scalar(select(func.count()).select_from(AgentWorkflow)) == 0
    finally:
        await engine.dispose()


@pytest.mark.asyncio
@pytest.mark.parametrize("deleted", ["course", "session"])
async def test_reply_rechecks_deletion_after_model_returns(bindings, monkeypatch, deleted):
    s = bindings
    activate_for_chat(s)
    entered, release = asyncio.Event(), asyncio.Event()

    class WaitingModel:
        async def chat(self, **kwargs):
            entered.set()
            await release.wait()
            return "Late reply"

    monkeypatch.setattr(chat, "create_chat_agent", lambda *args, **kwargs: WaitingModel())
    engine = async_engine(s)
    sessions = async_sessionmaker(engine, expire_on_commit=False)
    pending = None
    try:
        async with sessions() as first, sessions() as second:
            pending = asyncio.create_task(
                chat.send_message(
                    chat.ChatRequest(agent_id=s.a_agent_id, course_id=s.course_id, message="Question"), first, s.teacher
                )
            )
            await asyncio.wait_for(entered.wait(), timeout=5)
            if deleted == "course":
                await courses.delete_course(s.course_id, second, s.teacher)
            else:
                session_id = (await second.execute(select(ChatSession.id))).scalar_one()
                await chat.delete_session(session_id, second, s.teacher)
                await second.commit()
            release.set()
            with pytest.raises(HTTPException) as exc:
                await asyncio.wait_for(pending, timeout=5)
            assert exc.value.status_code == 404
            await first.rollback()
        with s.sessions() as db:
            assert db.scalar(select(func.count()).select_from(ChatSession)) == 0
            assert db.scalar(select(func.count()).select_from(ChatMessage)) == 0
    finally:
        release.set()
        if pending is not None:
            await asyncio.gather(pending, return_exceptions=True)
        await engine.dispose()


@pytest.mark.asyncio
async def test_delete_session_waits_before_scanning_messages_for_reply_save(bindings):
    s = bindings
    with s.sessions() as db:
        session = ChatSession(agent_id=s.a_agent_id, course_id=s.course_id, user_id=s.teacher.id, title="Conversation")
        db.add(session)
        db.commit()
        session_id = session.id
    engine = async_engine(s)
    sessions = async_sessionmaker(engine, expire_on_commit=False)
    try:
        async with sessions() as first, sessions() as second:

            async def save():
                session = (await first.execute(select(ChatSession).where(ChatSession.id == session_id))).scalar_one()
                result = await chat._save_assistant_message(db=first, session=session, content="Reply")
                await first.commit()
                return result

            async def remove():
                result = await chat.delete_session(session_id, second, s.teacher)
                await second.commit()
                return result

            _, result = await race(first, save, remove, expected_status=None)
            assert result == {"ok": True}
        with s.sessions() as db:
            assert db.scalar(select(func.count()).select_from(ChatMessage)) == 0
            assert db.get(ChatSession, session_id) is None
    finally:
        await engine.dispose()


@pytest.mark.asyncio
async def test_course_delete_locks_parent_sessions_before_touching_messages(bindings):
    s = bindings
    with s.sessions() as db:
        row = ChatSession(agent_id=s.a_agent_id, course_id=s.course_id, user_id=s.teacher.id, title="History")
        db.add(row)
        db.flush()
        db.add(ChatMessage(session_id=row.id, role="user", content="History"))
        db.commit()
        session_id = row.id
    engine = async_engine(s)
    sessions = async_sessionmaker(engine, expire_on_commit=False)
    ready, release = asyncio.Event(), asyncio.Event()
    first_task = second_task = None
    touched_messages = []
    try:
        async with sessions() as first, sessions() as second:
            first_execute, second_execute = first.execute, second.execute

            async def pause_after_parent_lock(statement, *args, **kwargs):
                result = await first_execute(statement, *args, **kwargs)
                if (
                    getattr(statement, "is_select", False)
                    and statement.column_descriptions[0].get("entity") is ChatSession
                ):
                    ready.set()
                    await release.wait()
                return result

            async def record_child_delete(statement, *args, **kwargs):
                if getattr(statement, "is_delete", False) and statement.table.name == "chat_messages":
                    touched_messages.append(True)
                return await second_execute(statement, *args, **kwargs)

            first.execute, second.execute = pause_after_parent_lock, record_child_delete

            async def remove_session():
                result = await chat.delete_session(session_id, first, s.teacher)
                await first.commit()
                return result

            first_task = asyncio.create_task(remove_session())
            await asyncio.wait_for(ready.wait(), timeout=5)
            second_task = asyncio.create_task(courses.delete_course(s.course_id, second, s.teacher))
            with pytest.raises(asyncio.TimeoutError):
                await asyncio.wait_for(asyncio.shield(second_task), timeout=0.1)
            assert not touched_messages
            release.set()
            assert (await asyncio.wait_for(first_task, timeout=5)) == {"ok": True}
            assert (await asyncio.wait_for(second_task, timeout=5))["message"] == "deleted"
        with s.sessions() as db:
            assert db.get(Course, s.course_id) is None
            assert db.scalar(select(func.count()).select_from(ChatMessage)) == 0
            assert db.scalar(select(func.count()).select_from(ChatSession)) == 0
    finally:
        release.set()
        await asyncio.gather(*[task for task in (first_task, second_task) if task is not None], return_exceptions=True)
        await engine.dispose()
