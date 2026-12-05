from dataclasses import asdict
from types import SimpleNamespace
from unittest.mock import AsyncMock

import pytest
from fastapi import HTTPException

from agent_core.factory import create_chat_agent
from agent_core.workflow import validate_workflow_dag
from api.routes import agents, chat
from core.agent_capability import get_published_course_agent_capability
from core.normalization import extract_json_object, normalize_bounded_score
from models.user import UserRole
from backend.tests.test_agent_platform_contracts import (
    FakeDB,
    FakeResult,
    make_agent,
    make_teacher,
    make_workflow,
    valid_workflow_dag,
)


@pytest.fixture
def managed_course(monkeypatch):
    monkeypatch.setattr(agents, "get_course_or_404", AsyncMock(return_value=SimpleNamespace(id=9, teacher_id=7)))


@pytest.mark.asyncio
async def test_created_agent_is_an_unpublished_draft(monkeypatch, managed_course):
    monkeypatch.setattr(agents, "_get_agent_by_course", AsyncMock(return_value=None))
    db = FakeDB()
    result = await agents.create_agent(
        agents.AgentInstanceCreate(course_id=9, name="Draft", system_prompt="draft prompt"), db, make_teacher()
    )
    assert result.is_active is False
    assert result.config["workflow_mode"] == "draft"
    with pytest.raises(ValueError, match="not been published"):
        create_chat_agent(result, course_id=9)


@pytest.mark.asyncio
async def test_update_cannot_bypass_publication_to_activate(monkeypatch, managed_course):
    monkeypatch.setattr(agents, "_get_agent_or_404", AsyncMock(return_value=make_agent()))
    db = FakeDB()
    with pytest.raises(HTTPException) as exc:
        await agents.update_agent(3, agents.AgentInstanceUpdate(is_active=True), db, make_teacher())
    assert exc.value.status_code == 409
    assert not db.committed


@pytest.mark.asyncio
async def test_chat_rejects_historical_active_draft():
    agent = make_agent()
    agent.is_active = True
    agent.config = {"workflow_mode": "draft"}
    with pytest.raises(HTTPException) as exc:
        await chat._resolve_agent(
            data=chat.ChatRequest(agent_id=3, course_id=9, message="hi"), db=FakeDB([FakeResult(scalar=agent)])
        )
    assert exc.value.status_code == 409


@pytest.mark.asyncio
@pytest.mark.parametrize("operation", ["list", "get"])
async def test_students_cannot_read_raw_workflow_answers(monkeypatch, managed_course, operation):
    monkeypatch.setattr(agents, "_get_agent_or_404", AsyncMock(return_value=make_agent()))
    monkeypatch.setattr(agents, "_get_workflow_or_404", AsyncMock(return_value=make_workflow()))
    student = SimpleNamespace(id=42, role=UserRole.STUDENT)
    db = FakeDB()
    with pytest.raises(HTTPException) as exc:
        if operation == "list":
            await agents.list_workflows(3, db, student)
        else:
            await agents.get_workflow(5, db, student)
    assert exc.value.status_code == 403
    assert not db.execute_calls


@pytest.mark.asyncio
async def test_capability_comes_from_snapshot_without_reading_drafts():
    agent = make_agent()
    workflow = make_workflow()
    agents._apply_workflow_publication(agent, workflow)
    workflow.workflow_dag["nodes"].append(
        {"id": "draft-secret", "data": {"nodeType": "grading_node", "referenceAnswer": "teacher answer"}}
    )
    db = FakeDB([FakeResult(scalar=agent)])
    capability = await get_published_course_agent_capability(db, course_id=9)
    payload = asdict(capability)
    assert payload["has_grading"] is False
    assert "workflow_dag" not in payload and "system_prompt" not in payload
    assert "teacher answer" not in str(payload)
    assert len(db.execute_calls) == 1


@pytest.mark.asyncio
async def test_agent_mutations_can_lock_and_refresh_the_row():
    agent = make_agent()
    db = FakeDB([FakeResult(scalar=agent)])
    assert await agents._get_agent_or_404(db, 3, for_update=True) is agent
    statement = db.execute_calls[0]
    assert statement._for_update_arg is not None
    assert statement.get_execution_options()["populate_existing"] is True


@pytest.mark.asyncio
async def test_grading_and_exercises_use_published_model_after_draft_edit():
    from workers.grading_task import _resolve_course_llm_config
    from education.exercise_engine import _get_active_course_agent_llm_config

    agent = make_agent()
    agents._apply_workflow_publication(agent, make_workflow())
    agent.llm_model, agent.llm_provider, agent.system_prompt = "glm-4", "zhipu", "unpublished prompt"
    sync_db = SimpleNamespace(execute=lambda statement: FakeResult(scalar=agent))
    grade = _resolve_course_llm_config(sync_db, course_id=9)
    exercise = await _get_active_course_agent_llm_config(FakeDB([FakeResult(scalar=agent)]), course_id=9)
    for settings in (grade, exercise):
        assert settings["model"] == "qwen-max"
        assert settings["provider"] == "dashscope"
        assert settings["system_prompt"] == "You are helpful."


@pytest.mark.asyncio
async def test_legacy_publication_freezes_runtime_and_capabilities_before_draft_edit(monkeypatch, managed_course):
    agent, workflow = make_agent(), make_workflow(is_active=True)
    agent.is_active = True
    agent.config = {
        "workflow_mode": "mapped_qa_pipeline",
        "top_k": 8,
        "workflow_summary": {"node_type_counts": {"input_node": 1, "llm_node": 1, "output_node": 1, "grading_node": 1}},
    }
    monkeypatch.setattr(agents, "_get_agent_or_404", AsyncMock(return_value=agent))
    await agents.update_agent(
        agent.id,
        agents.AgentInstanceUpdate(
            config={"top_k": 3},
            tools=[],
            llm_provider="zhipu",
            llm_model="glm-4",
            system_prompt="draft prompt",
        ),
        FakeDB([FakeResult(scalar=workflow)]),
        make_teacher(),
    )
    config = create_chat_agent(agent, course_id=9).config
    assert (config.llm_model, config.system_prompt, config.top_k, config.tools) == (
        "qwen-max",
        "You are helpful.",
        8,
        ["rag"],
    )
    capability = await get_published_course_agent_capability(FakeDB([FakeResult(scalar=agent)]), course_id=9)
    assert capability.has_grading and capability.can_chat


@pytest.mark.asyncio
async def test_legacy_freeze_without_active_workflow_keeps_capabilities_disabled():
    agent = make_agent()
    agent.is_active = True
    agent.config = {
        "workflow_mode": "mapped_qa_pipeline",
        "workflow_summary": {"node_type_counts": {"grading_node": 1}},
    }
    await agents._freeze_legacy_publication(FakeDB(), agent)
    capability = await get_published_course_agent_capability(FakeDB([FakeResult(scalar=agent)]), course_id=9)
    assert not capability.has_grading and not capability.can_chat


@pytest.mark.asyncio
async def test_historical_active_draft_never_exposes_capabilities():
    agent = make_agent()
    agent.is_active = True
    agent.config = {"workflow_mode": "draft"}
    db = FakeDB([FakeResult(scalar=agent), FakeResult(scalar=make_workflow(is_active=True))])
    capability = await get_published_course_agent_capability(db, course_id=9)
    assert capability.agent_id is None and not capability.has_grading
    assert len(db.execute_calls) == 1


@pytest.mark.parametrize(
    "field,kind", [("temperature", "llm"), ("maxTokens", "llm"), ("similarity", "rag"), ("maxScore", "grading")]
)
def test_large_json_integers_become_validation_errors(field, kind):
    dag = valid_workflow_dag()
    node = dag["nodes"][2 if kind == "llm" else 1]
    if kind == "grading":
        node["data"] = {"nodeType": "grading_node", "description": "Explain recursion"}
    node["data"][field] = 10**400
    assert validate_workflow_dag(dag, course_id=9)["errors"]


@pytest.mark.parametrize("raw", ['{"score": NaN}', '{"score": Infinity}', '{"score": -Infinity}', '{"score": 1e999}'])
def test_model_json_rejects_nonfinite_scores(raw):
    with pytest.raises(ValueError):
        extract_json_object(raw)


@pytest.mark.parametrize("value", [float("nan"), float("inf"), -(10**400), 10**400])
def test_score_normalization_never_emits_nonfinite_values(value):
    assert normalize_bounded_score(value, 100) == 0
