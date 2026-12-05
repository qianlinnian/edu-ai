"""Run explicitly with EDUAI_TEST_POSTGRES=1 against the local dev PostgreSQL.

All tables live in a unique temporary schema; existing project data is untouched.
"""

import os
import re
from types import SimpleNamespace
from uuid import uuid4

import pytest
from sqlalchemy import select, text
from sqlalchemy.ext.asyncio import async_sessionmaker, create_async_engine

from api.routes import agents
from core.config import get_settings
from core.database import Base
from models.agent import AgentInstance, AgentTemplate, AgentWorkflow
from models.course import Course
from models.user import User, UserRole

pytestmark = pytest.mark.skipif(os.environ.get("EDUAI_TEST_POSTGRES") != "1", reason="Explicit PostgreSQL integration opt-in required")


def graph(model):
    return {"nodes": [
        {"id": "in", "data": {"nodeType": "input_node"}},
        {"id": "model", "data": {"nodeType": "llm_node", "model": model}},
        {"id": "out", "data": {"nodeType": "output_node"}},
    ], "edges": [{"source": "in", "target": "model"}, {"source": "model", "target": "out"}]}


@pytest.mark.asyncio
async def test_stale_draft_session_cannot_roll_back_a_new_publication():
    schema = f"codex_test_{uuid4().hex}"
    assert re.fullmatch(r"codex_test_[0-9a-f]{32}", schema)
    engine = create_async_engine(get_settings().DATABASE_URL, echo=False)
    scoped = engine.execution_options(schema_translate_map={None: schema})
    sessions = async_sessionmaker(scoped, expire_on_commit=False)
    created = False
    try:
        async with engine.begin() as connection:
            await connection.execute(text(f'CREATE SCHEMA "{schema}"'))
            created = True
        async with scoped.begin() as connection:
            await connection.run_sync(lambda conn: Base.metadata.create_all(conn, tables=[
                User.__table__, Course.__table__, AgentTemplate.__table__, AgentInstance.__table__, AgentWorkflow.__table__,
            ]))
        async with sessions() as db:
            user = User(username="integration-teacher", email="integration@example.invalid", full_name="Integration teacher",
                        hashed_password="unused-test-value", role=UserRole.TEACHER)
            db.add(user)
            await db.flush()
            course = Course(name="Integration course", code="INTEGRATION", domain="test", teacher_id=user.id)
            db.add(course)
            await db.flush()
            agent = AgentInstance(course_id=course.id, name="Integration agent", config={}, system_prompt="published prompt",
                                  llm_provider="dashscope", llm_model="qwen-max", tools=[], created_by=user.id, is_active=False)
            db.add(agent)
            await db.flush()
            workflow = AgentWorkflow(agent_id=agent.id, name="Integration workflow", workflow_dag=graph("qwen-max"), is_active=True)
            db.add(workflow)
            await db.flush()
            agents._apply_workflow_publication(agent, workflow)
            await db.commit()
            agent_id, workflow_id, teacher_id = agent.id, workflow.id, user.id

        teacher = SimpleNamespace(id=teacher_id, role=UserRole.TEACHER)
        async with sessions() as stale_session, sessions() as publishing_session:
            stale = (await stale_session.execute(select(AgentInstance).where(AgentInstance.id == agent_id))).scalar_one()
            assert stale.config["workflow_dag"]["nodes"][1]["data"]["model"] == "qwen-max"
            version_two = (await publishing_session.execute(select(AgentWorkflow).where(AgentWorkflow.id == workflow_id))).scalar_one()
            version_two.workflow_dag = graph("deepseek-flash")
            await publishing_session.commit()
            await agents.publish_workflow(workflow_id, publishing_session, teacher)
            # The saving request already loaded V1 before V2 was committed.
            assert stale.config["workflow_dag"]["nodes"][1]["data"]["model"] == "qwen-max"
            await agents.update_agent(agent_id, agents.AgentInstanceUpdate(config={"top_k": 4}, system_prompt="new draft"), stale_session, teacher)

        async with sessions() as db:
            result = (await db.execute(select(AgentInstance).where(AgentInstance.id == agent_id))).scalar_one()
            assert result.config["workflow_dag"]["nodes"][1]["data"]["model"] == "deepseek-flash"
            assert result.config["published_agent_config"]["system_prompt"] == "published prompt"
            assert result.config["workflow_id"] == workflow_id
    finally:
        if created:
            assert re.fullmatch(r"codex_test_[0-9a-f]{32}", schema)
            async with engine.begin() as connection:
                await connection.execute(text(f'DROP SCHEMA "{schema}" CASCADE'))
        await engine.dispose()
