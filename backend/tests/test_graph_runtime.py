import asyncio
from copy import deepcopy
from types import SimpleNamespace

import pytest
from fastapi import HTTPException

from agent_core.config import AgentConfig
from agent_core.factory import create_chat_agent
from agent_core.graph_runtime import WorkflowAgent
from agent_core.workflow import build_agent_runtime_config_from_workflow, validate_workflow_dag
from api.routes import agents, chat


def node(node_id, kind, **data):
    return {"id": node_id, "data": {"nodeType": kind, "label": node_id, **data}}


def edge(source, target, handle=None):
    return {"source": source, "target": target, "sourceHandle": handle}


def workflow(*, rag=False):
    nodes = [node("in", "input_node"), node("llm", "llm_node", model="qwen-max"), node("out", "output_node")]
    edges = [edge("in", "llm"), edge("llm", "out")]
    if rag:
        nodes.insert(1, node("rag", "rag_node", course=9, topK=8, similarity=0.75))
        edges = [edge("in", "rag"), edge("rag", "llm"), edge("llm", "out")]
    return {"nodes": nodes, "edges": edges}


@pytest.fixture
def provider_calls(monkeypatch):
    calls = []

    class Provider:
        def __init__(self, model):
            self.model = model

        async def chat(self, messages, **kwargs):
            calls.append({"model": self.model, "messages": messages, **kwargs})
            return f"{self.model}({messages[-1]['content']})"

        async def chat_stream(self, messages, **kwargs):
            answer = await self.chat(messages, **kwargs)
            yield answer[:4]
            await asyncio.sleep(0)
            yield answer[4:]

    monkeypatch.setattr("agent_core.agent_base.get_llm_provider", lambda provider, model: Provider(model))
    return calls


@pytest.mark.asyncio
async def test_execution_uses_edges_not_canvas_array_order(provider_calls):
    dag = workflow()
    dag["nodes"].insert(1, node("first", "llm_node", model="deepseek-chat", temperature=0.2, maxTokens=123))
    dag["nodes"].reverse()
    dag["edges"] = [edge("in", "first"), edge("first", "llm"), edge("llm", "out")]
    result = await WorkflowAgent(AgentConfig(course_id=9), dag).run("hello")
    assert [step["node_id"] for step in result["trace"]] == ["in", "first", "llm", "out"]
    assert result["response"] == "qwen-max(deepseek-chat(hello))"
    assert provider_calls[0]["temperature"] == 0.2
    assert provider_calls[0]["max_tokens"] == 123


@pytest.mark.asyncio
@pytest.mark.parametrize("query,selected", [("please grade this", "yes"), ("explain a stack", "no")])
async def test_condition_runs_only_selected_branch(provider_calls, query, selected):
    dag = {
        "nodes": [
            node("in", "input_node"),
            node("if", "condition_node", condition="contains", value="grade"),
            node("yes", "llm_node", model="deepseek-chat"),
            node("no", "llm_node", model="qwen-max"),
            node("out", "output_node"),
        ],
        "edges": [
            edge("in", "if"),
            edge("if", "yes", "true"),
            edge("if", "no", "false"),
            edge("yes", "out"),
            edge("no", "out"),
        ],
    }
    agent = WorkflowAgent(AgentConfig(course_id=9), dag)
    result = await agent.run(query)
    assert [step["node_id"] for step in result["trace"]] == ["in", "if", selected, "out"]
    assert len(provider_calls) == 1
    assert result["node_outputs"]["if"] == ("true" if selected == "yes" else "false")


@pytest.mark.asyncio
async def test_rag_threshold_and_context_reach_model(monkeypatch, provider_calls):
    calls = []

    async def retrieve(db, course_id, query, **kwargs):
        calls.append((course_id, query, kwargs))
        return "Course evidence"

    monkeypatch.setattr("agent_core.graph_runtime.get_context", retrieve)
    result = await WorkflowAgent(AgentConfig(course_id=9), workflow(rag=True), context={"db": object()}).run("question")
    assert calls == [(9, "question", {"top_k": 8, "similarity_threshold": 0.75})]
    assert "Course evidence" in provider_calls[0]["messages"][0]["content"]
    assert result["node_outputs"]["rag"] == "Course evidence"


@pytest.mark.asyncio
async def test_removing_rag_skips_retrieval(monkeypatch, provider_calls):
    async def forbidden(*args, **kwargs):
        pytest.fail("A graph without a RAG node must not retrieve")

    monkeypatch.setattr("agent_core.graph_runtime.get_context", forbidden)
    result = await WorkflowAgent(AgentConfig(course_id=9), workflow(), context={"db": object()}).run("question")
    assert result["response"] == "qwen-max(question)"
    assert "No course material" not in provider_calls[0]["messages"][0]["content"]


@pytest.mark.asyncio
async def test_stream_only_emits_final_answer_and_node_events(provider_calls):
    dag = workflow()
    dag["nodes"].append(node("first", "llm_node", model="deepseek-chat"))
    dag["edges"] = [edge("in", "first"), edge("first", "llm"), edge("llm", "out")]
    agent = WorkflowAgent(AgentConfig(course_id=9), dag)
    events = [event async for event in agent.stream_events("hello")]
    assert "".join(e["content"] for e in events if e["type"] == "chunk") == "qwen-max(deepseek-chat(hello))"
    assert [e["node_id"] for e in events if e["type"] == "node_end"] == ["in", "first", "llm", "out"]
    assert events[0]["type"] == "node_start"
    assert events[-1]["type"] == "node_end"


@pytest.mark.asyncio
async def test_concurrent_runs_do_not_share_state(provider_calls):
    agent = WorkflowAgent(AgentConfig(course_id=9), workflow())
    a, b = await asyncio.gather(agent.run("one"), agent.run("two"))
    assert a["response"] == "qwen-max(one)"
    assert b["response"] == "qwen-max(two)"
    assert len(a["trace"]) == len(b["trace"]) == 3


@pytest.mark.parametrize(
    "dag", [None, {}, {"nodes": None, "edges": []}, {"nodes": 2, "edges": {}}, {"nodes": [None, {}], "edges": [None]}]
)
def test_malformed_workflows_report_errors(dag):
    assert validate_workflow_dag(dag, course_id=9)["errors"]


def test_cycle_disconnected_nodes_and_ambiguous_fanout_are_rejected():
    dag = workflow()
    dag["nodes"] += [node("a", "llm_node", model="qwen-max"), node("b", "llm_node", model="qwen-max")]
    dag["edges"] += [edge("a", "b"), edge("b", "a"), edge("in", "out")]
    errors = validate_workflow_dag(dag, course_id=9)["publish_errors"]
    assert "Workflow must be acyclic" in errors
    assert any("unreachable" in error for error in errors)
    assert any("one outgoing" in error for error in errors)
    with pytest.raises(ValueError):
        WorkflowAgent(AgentConfig(course_id=9), dag)


@pytest.mark.asyncio
@pytest.mark.parametrize("kind", ["grading_node", "exercise_node"])
async def test_structured_nodes_really_execute_and_return_json(monkeypatch, kind):
    async def grade(self, content, assignment):
        assert content == "student answer"
        assert assignment["description"] == "Explain recursion"
        return {"score": 80, "overall_comment": "ok"}

    async def exercise(self, topics, difficulty, count):
        assert topics == ["student answer"]
        return [{"question": "What is recursion?"}]

    monkeypatch.setattr("agent_core.graph_runtime.GradingAgent.grade", grade)
    monkeypatch.setattr("agent_core.graph_runtime.ExerciseAgent.generate_exercise", exercise)
    dag = {
        "nodes": [
            node("in", "input_node"),
            node("task", kind, description="Explain recursion"),
            node("out", "output_node"),
        ],
        "edges": [edge("in", "task"), edge("task", "out")],
    }
    runner = WorkflowAgent(AgentConfig(course_id=9), dag)
    result = await runner.run("student answer")
    assert result["node_outputs"]["task"]
    chunks = [chunk async for chunk in runner.chat_stream("student answer")]
    assert "".join(chunks) == result["response"]


@pytest.mark.asyncio
async def test_analytics_uses_authenticated_identity(monkeypatch):
    async def overview(db, *, student_id, course_id):
        assert student_id == 42
        assert course_id == 9
        return [{"mastery_score": 0.8}]

    monkeypatch.setattr("education.analytics_engine.student_mastery_overview", overview)
    dag = {
        "nodes": [node("in", "input_node"), node("task", "analytics_node", student_id=999), node("out", "output_node")],
        "edges": [edge("in", "task"), edge("task", "out")],
    }
    result = await WorkflowAgent(
        AgentConfig(course_id=9), dag, context={"db": object(), "user": SimpleNamespace(id=42, role="student")}
    ).run("hello")
    assert result["node_outputs"]["task"] == [{"mastery_score": 0.8}]


def test_publication_snapshot_is_independent_of_draft():
    from backend.tests.test_agent_platform_contracts import make_agent, make_workflow

    agent, draft = make_agent(), make_workflow(workflow_dag=workflow())
    agents._apply_workflow_publication(agent, draft)
    snapshot = deepcopy(agent.config)
    draft.workflow_dag["nodes"][1]["data"]["model"] = "glm-4"
    assert agent.config == snapshot
    assert isinstance(create_chat_agent(agent, course_id=9), WorkflowAgent)
    assert agent.published_node_types == ["input_node", "llm_node", "output_node"]


@pytest.mark.asyncio
async def test_save_draft_preserves_published_graph(monkeypatch):
    from backend.tests.test_agent_platform_contracts import FakeDB, make_agent, make_teacher, make_workflow

    agent = make_agent()
    agents._apply_workflow_publication(agent, make_workflow(workflow_dag=workflow()))
    graph = deepcopy(agent.config["workflow_dag"])
    monkeypatch.setattr(agents, "_get_agent_or_404", lambda *a, **kw: asyncio.sleep(0, result=agent))
    monkeypatch.setattr(
        agents, "get_course_or_404", lambda *a: asyncio.sleep(0, result=SimpleNamespace(id=9, teacher_id=7))
    )
    await agents.update_agent(
        agent.id,
        agents.AgentInstanceUpdate(config={"workflow_mode": "draft"}, system_prompt="new draft"),
        FakeDB(),
        make_teacher(),
    )
    assert agent.config["workflow_mode"] == "langgraph"
    assert agent.config["workflow_dag"] == graph
    assert create_chat_agent(agent, course_id=9).config.system_prompt == "You are helpful."


@pytest.mark.asyncio
async def test_preview_executes_without_database_writes(monkeypatch, provider_calls):
    from backend.tests.test_agent_platform_contracts import FakeDB, make_teacher

    db = FakeDB()
    monkeypatch.setattr(
        agents, "get_course_or_404", lambda *a: asyncio.sleep(0, result=SimpleNamespace(id=9, teacher_id=7))
    )
    result = await agents.preview_workflow(
        agents.WorkflowPreviewRequest(course_id=9, workflow_dag=workflow(), message="hello"), db, make_teacher()
    )
    assert result["response"] == "qwen-max(hello)"
    assert db.added == [] and not db.committed


@pytest.mark.asyncio
async def test_published_chat_route_runs_saved_graph(monkeypatch, provider_calls):
    from backend.tests.test_chat_route_contracts import FakeDB, FakeResult, make_agent, make_user

    agent = make_agent(course_id=9)
    agent.config = build_agent_runtime_config_from_workflow(workflow(), course_id=9)
    db = FakeDB(results=[FakeResult(scalar=agent), FakeResult(scalars=[])])
    monkeypatch.setattr(chat, "_resolve_course", lambda **kw: asyncio.sleep(0, result=SimpleNamespace(id=9)))
    monkeypatch.setattr(chat, "ensure_course_access", lambda *a, **kw: asyncio.sleep(0))
    result = await chat.send_message(chat.ChatRequest(agent_id=agent.id, course_id=9, message="hello"), db, make_user())
    assert result["message"].content == "qwen-max(hello)"


@pytest.mark.asyncio
async def test_published_stream_route_emits_node_events_and_saves_final_answer(monkeypatch, provider_calls):
    from backend.tests.test_chat_route_contracts import FakeDB, FakeResult, make_agent, make_user, parse_sse_events

    agent = make_agent(course_id=9)
    agent.config = build_agent_runtime_config_from_workflow(workflow(), course_id=9)
    db = FakeDB(results=[FakeResult(scalar=agent), FakeResult(scalars=[])])
    monkeypatch.setattr(chat, "_resolve_course", lambda **kw: asyncio.sleep(0, result=SimpleNamespace(id=9)))
    monkeypatch.setattr(chat, "ensure_course_access", lambda *a, **kw: asyncio.sleep(0))
    response = await chat.send_message_stream(
        chat.ChatRequest(agent_id=agent.id, course_id=9, message="hello"),
        db,
        make_user(),
    )
    payload = "".join([part async for part in response.body_iterator]).encode()
    events = parse_sse_events(payload)
    assert events[-1]["type"] == "done"
    assert [e["node_id"] for e in events if e["type"] == "node_end"] == ["in", "llm", "out"]
    assert db.added[-1].content == "qwen-max(hello)"
    assert db.commit_calls == 2


@pytest.mark.asyncio
async def test_preview_rejects_another_teachers_course(monkeypatch):
    from backend.tests.test_agent_platform_contracts import FakeDB, make_teacher

    db = FakeDB()
    monkeypatch.setattr(
        agents, "get_course_or_404", lambda *a: asyncio.sleep(0, result=SimpleNamespace(id=9, teacher_id=88))
    )
    with pytest.raises(HTTPException) as exc:
        await agents.preview_workflow(
            agents.WorkflowPreviewRequest(course_id=9, workflow_dag=workflow(), message="hello"),
            db,
            make_teacher(),
        )
    assert exc.value.status_code == 403
    assert not db.committed and not db.added


@pytest.mark.asyncio
async def test_model_failure_stops_graph_without_a_fallback_answer(monkeypatch):
    class BrokenProvider:
        async def chat(self, *a, **kw):
            raise RuntimeError("model unavailable")

    monkeypatch.setattr("agent_core.agent_base.get_llm_provider", lambda *a: BrokenProvider())
    with pytest.raises(RuntimeError, match="model unavailable"):
        await WorkflowAgent(AgentConfig(course_id=9), workflow()).run("hello")


@pytest.mark.asyncio
async def test_retrieval_applies_cosine_similarity_filter(monkeypatch):
    from agent_core import rag_chain

    statements = []

    class DB:
        async def execute(self, statement):
            statements.append(statement)
            if len(statements) == 1:
                return SimpleNamespace(scalar_one_or_none=lambda: 1)
            return SimpleNamespace(scalars=lambda: SimpleNamespace(all=lambda: []))

    monkeypatch.setattr(rag_chain, "embed_query", lambda query: asyncio.sleep(0, result=[0.1, 0.2]))
    await rag_chain.retrieve_chunks(DB(), 9, "hello", top_k=8, similarity_threshold=0.75)
    compiled = statements[-1].compile()
    assert "<=" in str(compiled)
    assert 0.25 in compiled.params.values()
    assert 9 in compiled.params.values()
