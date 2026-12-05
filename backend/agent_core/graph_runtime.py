"""Compile the saved canvas into an executable, request-scoped LangGraph."""

import json
from contextlib import aclosing
from dataclasses import replace
from typing import Any, TypedDict

from langgraph.config import get_stream_writer
from langgraph.graph import END, START, StateGraph

from agent_core.agent_base import (
    EduAgentBase,
    ExerciseAgent,
    GradingAgent,
    build_qa_system_prompt,
    sanitize_history,
)
from agent_core.config import AgentConfig
from agent_core.rag_chain import get_context
from agent_core.workflow import infer_llm_provider_from_model, validate_workflow_dag


class WorkflowState(TypedDict, total=False):
    query: str
    text: str
    history: list[dict]
    retrieved_context: str
    rag_used: bool
    branch: str
    response: str
    trace: list[dict]
    node_outputs: dict[str, Any]
    streaming: bool
    streamed: bool


class WorkflowAgent:
    """Run only the nodes reached by the canvas edges, with isolated per-run state."""

    def __init__(self, config: AgentConfig, workflow_dag: dict, *, context: dict | None = None):
        validation = validate_workflow_dag(workflow_dag, course_id=config.course_id)
        errors = validation["errors"] + validation["publish_errors"]
        if errors:
            raise ValueError("Workflow validation failed: " + "; ".join(errors))
        self.config = config
        self.context = context or {}
        self.nodes = {n["id"]: n for n in workflow_dag["nodes"]}
        self.edges = workflow_dag["edges"]
        names = {node_id: f"step_{index}" for index, node_id in enumerate(self.nodes)}
        graph = StateGraph(WorkflowState)
        for node_id in self.nodes:
            graph.add_node(names[node_id], self._handler(node_id))
        for node_id, node in self.nodes.items():
            kind = node["data"]["nodeType"]
            outgoing = [e for e in self.edges if e["source"] == node_id]
            if kind == "input_node":
                graph.add_edge(START, names[node_id])
            if kind == "output_node":
                graph.add_edge(names[node_id], END)
            elif kind == "condition_node":
                graph.add_conditional_edges(
                    names[node_id],
                    lambda state: state["branch"],
                    {e["sourceHandle"]: names[e["target"]] for e in outgoing},
                )
            else:
                graph.add_edge(names[node_id], names[outgoing[0]["target"]])
        self.graph = graph.compile()

    def _node_config(self, data: dict) -> AgentConfig:
        # Defaults must not depend on which unexecuted LLM happens to appear first in the JSON array.
        model = data.get("model") or AgentConfig.llm_model
        default_temperature = {"grading_node": 0.2, "exercise_node": 0.3}.get(
            data["nodeType"],
            self.config.temperature,
        )
        return replace(
            self.config,
            system_prompt=data.get("systemPrompt") or self.config.system_prompt,
            llm_model=model,
            llm_provider=infer_llm_provider_from_model(model),
            temperature=data.get("temperature", default_temperature),
            max_tokens=data.get("maxTokens", self.config.max_tokens),
        )

    def _handler(self, node_id: str):
        async def run(state: WorkflowState) -> dict:
            node = self.nodes[node_id]
            kind, data = node["data"]["nodeType"], node["data"]
            writer = get_stream_writer() if state.get("streaming") else lambda event: None
            event = {"node_id": node_id, "node_type": kind, "label": data.get("label", node_id)}
            writer({"type": "node_start", **event})
            try:
                updates = await self._execute(node_id, kind, data, state, writer)
            except Exception:
                writer({"type": "node_error", **event})
                raise
            text = updates.get("text", state.get("text", ""))
            value = updates.pop("value", text)
            trace = [*state.get("trace", []), {**event, "status": "completed"}]
            outputs = {**state.get("node_outputs", {}), node_id: value}
            writer({"type": "node_end", **event})
            return {**updates, "trace": trace, "node_outputs": outputs}

        return run

    async def _execute(self, node_id: str, kind: str, data: dict, state: WorkflowState, writer) -> dict:
        text = state.get("text", state["query"])
        if kind == "input_node":
            return {"text": state["query"]}
        if kind == "rag_node":
            db = self.context.get("db")
            if db is None:
                raise ValueError("RAG node requires a database session")
            material = await get_context(
                db,
                self.config.course_id,
                text,
                top_k=data["topK"],
                similarity_threshold=data["similarity"],
            )
            return {"retrieved_context": material, "rag_used": True, "value": material}
        if kind == "condition_node":
            matched = (
                bool(state.get("retrieved_context"))
                if data.get("condition", "has_context") == "has_context"
                else str(data["value"]).casefold() in text.casefold()
            )
            branch = "true" if matched else "false"
            return {"branch": branch, "value": branch}
        if kind == "llm_node":
            config = self._node_config(data)
            prompt = config.system_prompt
            if state.get("rag_used"):
                prompt = build_qa_system_prompt(prompt, state.get("retrieved_context", ""))
            messages = [
                {"role": "system", "content": prompt},
                *sanitize_history(state.get("history")),
                {"role": "user", "content": text},
            ]
            agent = EduAgentBase(config)
            # Only the final model's tokens belong to the chat answer.
            target = next(e["target"] for e in self.edges if e["source"] == node_id)
            final_model = self.nodes[target]["data"]["nodeType"] == "output_node"
            if state.get("streaming") and final_model:
                chunks = []
                async with aclosing(agent._stream_model(messages)) as stream:
                    async for chunk in stream:
                        chunks.append(chunk)
                        writer({"type": "chunk", "content": chunk})
                return {"text": "".join(chunks), "streamed": True}
            return {"text": await agent._call_model(messages)}
        if kind == "grading_node":
            result = await GradingAgent(self._node_config(data)).grade(
                text,
                {
                    "title": data.get("label", "Workflow grading"),
                    "description": data["description"],
                    "assignment_type": "text",
                    "max_score": data.get("maxScore", 100),
                    "rubric": data.get("rubricText", ""),
                    "reference_answer": data.get("referenceAnswer", ""),
                    "course_material_context": state.get("retrieved_context", ""),
                },
            )
            return {"text": json.dumps(result, ensure_ascii=False, allow_nan=False), "value": result}
        if kind == "exercise_node":
            result = await ExerciseAgent(self._node_config(data)).generate_exercise(
                [data.get("topic") or text],
                difficulty=data.get("difficulty", 2),
                count=data.get("count", 5),
            )
            return {"text": json.dumps(result, ensure_ascii=False, allow_nan=False), "value": result}
        if kind == "analytics_node":
            from education.analytics_engine import class_report, student_mastery_overview

            user, db = self.context.get("user"), self.context.get("db")
            if user is None or db is None:
                raise ValueError("Analytics node requires an authenticated user and database session")
            # Identity comes from the server, never from editable node data.
            if user.role in {"teacher", "admin"}:
                result = await class_report(db, course_id=self.config.course_id)
            else:
                result = await student_mastery_overview(db, student_id=user.id, course_id=self.config.course_id)
            return {"text": json.dumps(result, ensure_ascii=False, allow_nan=False), "value": result}
        if kind == "output_node":
            if not state.get("streamed"):
                writer({"type": "chunk", "content": text})
            return {"response": text}
        raise ValueError(f"Unsupported workflow node: {kind}")

    @staticmethod
    def _input(query: str, history: list[dict] | None, *, streaming: bool) -> WorkflowState:
        return {
            "query": query,
            "text": query,
            "history": history or [],
            "streaming": streaming,
            "streamed": False,
            "trace": [],
            "node_outputs": {},
        }

    async def run(self, query: str, history: list[dict] | None = None) -> WorkflowState:
        return await self.graph.ainvoke(self._input(query, history, streaming=False), {"recursion_limit": 128})

    async def chat(self, query: str, history: list[dict] | None = None, context: dict | None = None) -> str:
        return (await self.run(query, history))["response"]

    async def stream_events(self, query: str, history: list[dict] | None = None):
        async with aclosing(
            self.graph.astream(
                self._input(query, history, streaming=True),
                {"recursion_limit": 128},
                stream_mode="custom",
            )
        ) as stream:
            async for event in stream:
                yield event

    async def chat_stream(self, query: str, history: list[dict] | None = None, context: dict | None = None):
        async with aclosing(self.stream_events(query, history)) as stream:
            async for event in stream:
                if event["type"] == "chunk":
                    yield event["content"]
