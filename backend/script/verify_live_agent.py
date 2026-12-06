"""Opt-in real-provider + authenticated HTTP workflow verification.

Run from any directory: python backend/script/verify_live_agent.py --report PATH.json
Uses real model credentials and a disposable PostgreSQL schema, never business rows.
Only synthetic prompts and sanitized status/trace evidence enter the report.
"""

import argparse
import asyncio
from datetime import datetime, timezone
import json
import logging
import os
from pathlib import Path
import re
import secrets
import sys
import time
from uuid import uuid4

os.environ["DEBUG"] = "false"  # Never log SQL parameters or credential-bearing rows.
if __name__ == "__main__":
    os.environ["SECRET_KEY"] = secrets.token_urlsafe(48)
sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

import httpx  # noqa: E402
from sqlalchemy import text  # noqa: E402
from sqlalchemy.ext.asyncio import async_sessionmaker, create_async_engine  # noqa: E402

from agent_core.llm_provider import get_llm_provider  # noqa: E402
from agent_core.workflow import infer_llm_provider_from_model  # noqa: E402
from core.config import get_settings  # noqa: E402
from core.database import Base, get_db  # noqa: E402
from core.security import create_access_token  # noqa: E402
from main import app  # noqa: E402
from models.course import Course, CourseResource, Enrollment, ResourceChunk  # noqa: E402
from models.user import User, UserRole  # noqa: E402


class VerificationFailure(Exception):
    pass


def require(condition, code):
    if not condition:
        raise VerificationFailure(code)


def safe_error(exc):
    result = {"error_type": type(exc).__name__}
    if isinstance(getattr(exc, "status_code", None), int):
        result["http_status"] = exc.status_code
    if isinstance(exc, VerificationFailure):
        result["check"] = str(exc)  # Only hard-coded verification codes, never SDK text.
    return result


def node(name, kind, **data):
    return {
        "id": name,
        "type": "custom",
        "position": {"x": 20, "y": 20},
        "data": {"nodeType": kind, "label": name, **data},
    }


def edge(source, target, handle=None):
    return {"id": f"{source}-{target}", "source": source, "target": target, "sourceHandle": handle}


def chain(model, suffix="V1"):
    # Deliberately reverse the node array. The edges, not array order, must execute.
    first = "9" if suffix == "V2" else "7"
    return {
        "nodes": [
            node("out", "output_node"),
            node(
                "second",
                "llm_node",
                model=model,
                temperature=0,
                maxTokens=64,
                systemPrompt="The user message contains one integer. Multiply that integer by 6. Return only the resulting integer, without Markdown or explanation.",
            ),
            node(
                "first",
                "llm_node",
                model=model,
                temperature=0,
                maxTokens=64,
                systemPrompt=f"Calculate {first} minus 0. Return only the resulting single integer, without Markdown or explanation.",
            ),
            node("in", "input_node"),
        ],
        "edges": [edge("in", "first"), edge("first", "second"), edge("second", "out")],
    }


class LiveVerification:
    def __init__(self, model, providers=("dashscope", "zhipu", "deepseek"), skip_embedding_rag=False):
        self.model = model
        self.provider_names = providers
        self.skip_embedding_rag = skip_embedding_rag
        self.report = {
            "started_at_utc": datetime.now(timezone.utc).isoformat(),
            "model": model,
            "providers": [],
            "checks": [],
            "cleanup_complete": False,
        }

    def record(self, name, status="passed", **details):
        item = {"name": name, "status": status, **details}
        self.report["checks"].append(item)
        print(json.dumps(item, ensure_ascii=False), flush=True)

    async def providers(self):
        for name in self.provider_names:
            started = time.monotonic()
            result = {"provider": name}
            try:
                provider = get_llm_provider(name)
                result["request_model"] = provider._request_parameters({})["model"]
                answer = await asyncio.wait_for(
                    provider.chat(
                        [{"role": "user", "content": "Return only the integer 7. No Markdown or explanation."}],
                        temperature=0,
                        max_tokens=64,
                    ),
                    timeout=45,
                )
                require(answer.strip() == "7", "provider_marker_mismatch")
                result["status"] = "passed"
            except Exception as exc:
                result.update(status="blocked", **safe_error(exc))
            result["seconds"] = round(time.monotonic() - started, 2)
            self.report["providers"].append(result)
            print(json.dumps(result), flush=True)

    async def run(self):
        settings = get_settings()
        schema = f"codex_live_{uuid4().hex}"
        require(bool(re.fullmatch(r"codex_live_[0-9a-f]{32}", schema)), "unsafe_schema")
        engine = create_async_engine(settings.DATABASE_URL, echo=False, connect_args={"timeout": 5})
        scoped = engine.execution_options(schema_translate_map={None: schema})
        sessions = async_sessionmaker(scoped, expire_on_commit=False)
        created = False
        previous = app.dependency_overrides.get(get_db)
        try:
            async with engine.begin() as db:
                await db.execute(text(f'CREATE SCHEMA "{schema}"'))
                created = True
            async with scoped.begin() as db:
                await db.run_sync(Base.metadata.create_all)
            async with sessions() as db:
                teacher = User(
                    username="live-teacher",
                    email="teacher@example.invalid",
                    full_name="Live teacher",
                    role=UserRole.TEACHER,
                    hashed_password="unused-live-fixture",
                )
                student = User(
                    username="live-student",
                    email="student@example.invalid",
                    full_name="Live student",
                    role=UserRole.STUDENT,
                    hashed_password="unused-live-fixture",
                )
                db.add_all([teacher, student])
                await db.flush()
                course = Course(name="Live verification", code="LIVE", domain="test", teacher_id=teacher.id)
                db.add(course)
                await db.flush()
                db.add(Enrollment(student_id=student.id, course_id=course.id))
                await db.commit()
                course_id = course.id
                # Tokens remain in memory, never command arguments, artifacts or logs.
                teacher_headers = {"Authorization": "Bearer " + create_access_token({"sub": str(teacher.id)})}
                student_headers = {"Authorization": "Bearer " + create_access_token({"sub": str(student.id)})}

            async def isolated_db():
                async with sessions() as db:
                    try:
                        yield db
                        await db.commit()
                    except BaseException:
                        await db.rollback()
                        raise

            app.dependency_overrides[get_db] = isolated_db
            transport = httpx.ASGITransport(app=app, raise_app_exceptions=False)
            async with httpx.AsyncClient(transport=transport, base_url="http://live-verification.local") as client:
                prefix = settings.API_PREFIX

                async def request(method, path, *, payload=None, student=False):
                    async with asyncio.timeout(110):
                        response = await client.request(
                            method, prefix + path, json=payload, headers=student_headers if student else teacher_headers
                        )
                    require(response.is_success, f"http_{response.status_code}")
                    return response

                async def preview(dag, query="Start"):
                    return (
                        await request(
                            "POST",
                            "/agents/workflows/preview",
                            payload={"course_id": course_id, "workflow_dag": dag, "message": query},
                        )
                    ).json()

                async def attempt(name, operation):
                    try:
                        details = await operation()
                        self.record(name, **(details or {}))
                    except Exception as exc:
                        self.record(name, "failed", **safe_error(exc))

                async def ordered_chain():
                    result = await preview(chain(self.model))
                    expected = ["in", "first", "second", "out"]
                    require([step["node_id"] for step in result["trace"]] == expected, "edge_order_mismatch")
                    require(result["node_outputs"]["first"].strip() == "7", "first_output_mismatch")
                    require(result["response"].strip() == "42", "node_handoff_failed")
                    return {"trace": expected, "handoff_verified": True}

                await attempt("edges_and_node_handoff", ordered_chain)

                async def rewired_chain():
                    dag = chain(self.model)
                    dag["edges"] = [edge("in", "second"), edge("second", "first"), edge("first", "out")]
                    result = await preview(dag)
                    expected = ["in", "second", "first", "out"]
                    require([step["node_id"] for step in result["trace"]] == expected, "rewired_order_mismatch")
                    # Rewiring changes the terminal model. Its free-text answer
                    # must be returned verbatim, even if its formatting differs.
                    require(bool(result["response"].strip()), "rewired_reply_missing")
                    require(result["response"] == result["node_outputs"]["first"], "rewired_result_mismatch")
                    return {"trace": expected, "final_node": "first"}

                await attempt("rewiring_changes_execution", rewired_chain)

                for selected in ("true", "false"):

                    async def branch(selected=selected):
                        dag = {
                            "nodes": [
                                node("out", "output_node"),
                                node("if", "condition_node", condition="contains", value="ROUTE_TRUE"),
                                node("in", "input_node"),
                                *[
                                    node(
                                        kind,
                                        "llm_node",
                                        model=self.model
                                        if kind == selected
                                        else {
                                            "zhipu": "glm-should-not-run",
                                            "deepseek": "deepseek-should-not-run",
                                            "dashscope": "qwen-should-not-run",
                                        }[infer_llm_provider_from_model(self.model)],
                                        temperature=0,
                                        maxTokens=64,
                                        systemPrompt=f"Return only the single word {kind.upper()}. No Markdown or explanation.",
                                    )
                                    for kind in ("true", "false")
                                ],
                            ],
                            "edges": [
                                edge("in", "if"),
                                edge("if", "true", "true"),
                                edge("if", "false", "false"),
                                edge("true", "out"),
                                edge("false", "out"),
                            ],
                        }
                        result = await preview(dag, "ROUTE_TRUE" if selected == "true" else "Other route")
                        expected = ["in", "if", selected, "out"]
                        require([step["node_id"] for step in result["trace"]] == expected, "branch_trace_mismatch")
                        require(result["response"].strip().upper() == selected.upper(), "branch_reply_mismatch")
                        require(
                            ("false" if selected == "true" else "true") not in result["node_outputs"],
                            "unselected_branch_executed",
                        )
                        return {"trace": expected, "unselected_model_not_called": True}

                    await attempt(f"condition_{selected}", branch)

                async def empty_rag():
                    dag = {
                        "nodes": [
                            node("in", "input_node"),
                            node("rag", "rag_node", course=course_id, topK=3, similarity=0.5),
                            node(
                                "llm",
                                "llm_node",
                                model=self.model,
                                temperature=0,
                                maxTokens=64,
                                systemPrompt="Return only the integer 101. No Markdown or explanation.",
                            ),
                            node("out", "output_node"),
                        ],
                        "edges": [edge("in", "rag"), edge("rag", "llm"), edge("llm", "out")],
                    }
                    result = await preview(dag)
                    require(result["node_outputs"]["rag"] == "", "empty_context_mismatch")
                    require(bool(result["response"].strip()), "empty_course_reply_missing")
                    return {"trace": [step["node_id"] for step in result["trace"]]}

                await attempt("empty_course_rag", empty_rag)

                for kind in ("grading_node", "exercise_node", "analytics_node"):

                    async def structured(kind=kind):
                        data = {"model": self.model, "maxTokens": 768, "temperature": 0}
                        if kind == "grading_node":
                            data.update(
                                description="Explain 2+2. Award up to 20 points for a correct answer.",
                                maxScore=20,
                                referenceAnswer="2+2=4",
                            )
                        if kind == "exercise_node":
                            data.update(topic="Addition of integers", count=1, difficulty=1)
                        dag = {
                            "nodes": [node("in", "input_node"), node("task", kind, **data), node("out", "output_node")],
                            "edges": [edge("in", "task"), edge("task", "out")],
                        }
                        result = await preview(dag, "2+2=4")
                        value = result["node_outputs"]["task"]
                        if kind == "grading_node":
                            require(isinstance(value, dict) and 0 <= value["score"] <= 20, "grading_score_invalid")
                        elif kind == "exercise_node":
                            require(
                                isinstance(value, list) and len(value) == 1 and bool(value[0].get("question")),
                                "exercise_output_invalid",
                            )
                        else:
                            require(
                                isinstance(value, dict) and value["course_id"] == course_id, "analytics_scope_invalid"
                            )
                        return {
                            "trace": [step["node_id"] for step in result["trace"]],
                            "structured_output_verified": True,
                        }

                    await attempt(kind, structured)

                async def publication():
                    agent = (
                        await request(
                            "POST",
                            "/agents/instances",
                            payload={
                                "course_id": course_id,
                                "name": "Live Agent",
                                "system_prompt": "Follow node instructions.",
                                "llm_provider": "zhipu",
                                "llm_model": self.model,
                            },
                        )
                    ).json()
                    workflow = (
                        await request(
                            "POST",
                            "/agents/workflows",
                            payload={"agent_id": agent["id"], "name": "Live canvas", "workflow_dag": chain(self.model)},
                        )
                    ).json()
                    path = f"/agents/workflows/{workflow['id']}"
                    await request("POST", path + "/publish")
                    await request("PUT", path, payload={"workflow_dag": chain(self.model, "V2")})
                    old = (
                        await request(
                            "POST",
                            "/chat/send",
                            student=True,
                            payload={"agent_id": agent["id"], "course_id": course_id, "message": "Start"},
                        )
                    ).json()
                    require(old["message"]["content"].strip() == "42", "draft_leaked_into_published_chat")
                    await request("POST", path + "/publish")
                    stream = await request(
                        "POST",
                        "/chat/send-stream",
                        student=True,
                        payload={"agent_id": agent["id"], "course_id": course_id, "message": "Start"},
                    )
                    events = [json.loads(line[6:]) for line in stream.text.splitlines() if line.startswith("data: ")]
                    require(not any(e["type"] == "error" for e in events), "stream_error")
                    require(
                        "".join(e["content"] for e in events if e["type"] == "chunk").strip() == "54",
                        "stream_reply_mismatch",
                    )
                    expected = ["in", "first", "second", "out"]
                    require(
                        [e["node_id"] for e in events if e["type"] == "node_end"] == expected, "stream_trace_mismatch"
                    )
                    require(events[-1]["type"] == "done", "stream_did_not_complete")
                    return {"trace": expected, "draft_isolation_verified": True, "published_stream_verified": True}

                await attempt("published_snapshot_and_stream", publication)

                # Real evidence is not fabricated if the embedding key is unavailable.
                if self.skip_embedding_rag:
                    self.record("real_embedding_rag", "not_requested")
                    return
                try:
                    vectors = await get_llm_provider("dashscope").embedding(
                        ["Live RAG evidence: the course code word is ORCHID."]
                    )
                    require(len(vectors) == 1 and len(vectors[0]) == 1024, "embedding_dimensions_changed")
                except Exception as exc:
                    self.record("real_embedding_rag", "blocked", **safe_error(exc))
                else:
                    async with sessions() as db:
                        resource = CourseResource(
                            course_id=course_id,
                            name="Synthetic evidence",
                            file_type="txt",
                            file_path="live-verification/memory-only.txt",
                        )
                        db.add(resource)
                        await db.flush()
                        db.add(
                            ResourceChunk(
                                course_id=course_id,
                                resource_id=resource.id,
                                chunk_index=0,
                                content="Live RAG evidence: the course code word is ORCHID.",
                                embedding=vectors[0],
                            )
                        )
                        await db.commit()

                    async def rag():
                        dag = {
                            "nodes": [
                                node("in", "input_node"),
                                node("rag", "rag_node", course=course_id, topK=1, similarity=0),
                                node(
                                    "llm",
                                    "llm_node",
                                    model=self.model,
                                    maxTokens=64,
                                    temperature=0,
                                    systemPrompt="Use the supplied course evidence. Return only the course code word.",
                                ),
                                node("out", "output_node"),
                            ],
                            "edges": [edge("in", "rag"), edge("rag", "llm"), edge("llm", "out")],
                        }
                        result = await preview(dag, "What is the course code word?")
                        require(
                            "ORCHID" in result["node_outputs"]["rag"] and "ORCHID" in result["response"],
                            "rag_evidence_not_used",
                        )
                        return {"trace": [step["node_id"] for step in result["trace"]]}

                    await attempt("real_embedding_rag", rag)
        finally:
            if previous is None:
                app.dependency_overrides.pop(get_db, None)
            else:
                app.dependency_overrides[get_db] = previous
            if created:
                require(bool(re.fullmatch(r"codex_live_[0-9a-f]{32}", schema)), "unsafe_cleanup")
                async with engine.begin() as db:
                    await db.execute(text(f'DROP SCHEMA "{schema}" CASCADE'))
            await engine.dispose()
            self.report["cleanup_complete"] = True


async def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--model", default="glm-4")
    parser.add_argument("--providers", default="dashscope,zhipu,deepseek", help="Comma-separated provider probes")
    parser.add_argument(
        "--skip-embedding-rag",
        action="store_true",
        help="Exclude populated RAG when its provider is outside the agreed scope",
    )
    parser.add_argument("--report", type=Path)
    args = parser.parse_args()
    logging.getLogger("httpx").setLevel(logging.WARNING)
    providers = tuple(args.providers.split(","))
    require(
        bool(providers) and all(name in {"dashscope", "zhipu", "deepseek"} for name in providers),
        "unsupported_probe_provider",
    )
    require(infer_llm_provider_from_model(args.model) in providers, "workflow_provider_must_be_in_probe_scope")
    verification = LiveVerification(args.model, providers=providers, skip_embedding_rag=args.skip_embedding_rag)
    try:
        async with asyncio.timeout(420):
            await verification.providers()
            await verification.run()
    except Exception as exc:
        verification.record("verification_runtime", "failed", **safe_error(exc))
    report = verification.report
    report["finished_at_utc"] = datetime.now(timezone.utc).isoformat()
    report["result"] = (
        "failed"
        if not report["cleanup_complete"] or any(c["status"] == "failed" for c in report["checks"])
        else "blocked"
        if any(c["status"] == "blocked" for c in [*report["checks"], *report["providers"]])
        else "passed"
    )
    if args.report:
        require(args.report.suffix == ".json", "report_requires_json_extension")
        args.report.parent.mkdir(parents=True, exist_ok=True)
        args.report.write_text(json.dumps(report, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")
    print(json.dumps({"result": report["result"], "cleanup_complete": report["cleanup_complete"]}), flush=True)
    return {"passed": 0, "failed": 1, "blocked": 2}[report["result"]]


if __name__ == "__main__":
    raise SystemExit(asyncio.run(main()))
