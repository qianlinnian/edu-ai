"""Temporary loopback-only UI fixture for the real AgentBuilder component.

The fixture uses a disposable PG schema and injects its own in-memory test JWT.
No real account passwords/tokens enter the browser. This is not a production app.
Stop via POST /__live_fixture__/stop; a timer also stops and cleans up the fixture.
"""

import argparse
import asyncio
from datetime import datetime, timezone
import hashlib
import json
import os
from pathlib import Path
import re
import secrets
import sys
from uuid import uuid4

os.environ["DEBUG"] = "false"
os.environ["SECRET_KEY"] = secrets.token_urlsafe(48)
sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from sqlalchemy import text  # noqa: E402
from sqlalchemy.ext.asyncio import async_sessionmaker, create_async_engine  # noqa: E402
from starlette.responses import JSONResponse  # noqa: E402
import uvicorn  # noqa: E402

from api.routes.agents import _apply_workflow_publication  # noqa: E402
from core.config import get_settings  # noqa: E402
from core.database import Base, get_db  # noqa: E402
from core.security import create_access_token  # noqa: E402
from main import app  # noqa: E402
from models.agent import AgentInstance, AgentWorkflow  # noqa: E402
from models.course import Course  # noqa: E402
from models.user import User, UserRole  # noqa: E402
from script.verify_live_agent import chain  # noqa: E402


async def serve(args):
    schema = f"codex_ui_{uuid4().hex}"
    assert re.fullmatch(r"codex_ui_[0-9a-f]{32}", schema)
    settings = get_settings()
    engine = create_async_engine(settings.DATABASE_URL, echo=False, connect_args={"timeout": 5})
    scoped = engine.execution_options(schema_translate_map={None: schema})
    sessions = async_sessionmaker(scoped, expire_on_commit=False)
    owned_files = []
    created = False
    previous = app.dependency_overrides.get(get_db)
    timer = None
    try:
        async with engine.begin() as db:
            await db.execute(text(f'CREATE SCHEMA "{schema}"'))
            created = True
        async with scoped.begin() as db:
            await db.run_sync(Base.metadata.create_all)
        async with sessions() as db:
            teacher = User(
                username="ui-fixture",
                email="ui@example.invalid",
                full_name="UI fixture",
                role=UserRole.TEACHER,
                hashed_password="unused-ui-fixture",
            )
            db.add(teacher)
            await db.flush()
            course = Course(name="临时真实联调课程", code="LIVE-UI", domain="test", teacher_id=teacher.id)
            db.add(course)
            await db.flush()
            agent = AgentInstance(
                course_id=course.id,
                name="真实联调 Agent",
                system_prompt="Follow node instructions.",
                config={"workflow_mode": "draft"},
                tools=[],
                llm_provider="zhipu",
                llm_model=args.model,
                created_by=teacher.id,
                is_active=False,
            )
            db.add(agent)
            await db.flush()
            dag = chain(args.model, "UI")
            labels = {"in": "用户输入", "first": "第一步生成数字", "second": "第二步计算乘六", "out": "输出结果"}
            for node in dag["nodes"]:
                node["position"] = {"x": 30 + ["in", "first", "second", "out"].index(node["id"]) * 220, "y": 100}
                node["data"]["label"] = labels[node["id"]]
            workflow = AgentWorkflow(agent_id=agent.id, name="真实联调画布", workflow_dag=dag, is_active=True)
            db.add(workflow)
            await db.flush()
            _apply_workflow_publication(agent, workflow)
            await db.commit()
            token = create_access_token({"sub": str(teacher.id)}).encode()

        async def fixture_db():
            async with sessions() as db:
                try:
                    yield db
                    await db.commit()
                except BaseException:
                    await db.rollback()
                    raise

        app.dependency_overrides[get_db] = fixture_db

        class LoopbackFixture:
            server = None

            async def __call__(self, scope, receive, send):
                if scope["type"] == "http":
                    headers = dict(scope["headers"])
                    host = headers.get(b"host", b"").decode()
                    origin = headers.get(b"origin", b"").decode()
                    if (
                        host != f"127.0.0.1:{args.port}"
                        or origin not in ("", f"http://127.0.0.1:{args.frontend_port}")
                        or scope.get("client", (None,))[0] != "127.0.0.1"
                    ):
                        await JSONResponse({"detail": "Fixture origin denied"}, status_code=403)(scope, receive, send)
                        return
                    if scope["path"] == "/__live_fixture__/stop" and scope["method"] == "POST":
                        self.server.should_exit = True
                        await JSONResponse({"stopping": True})(scope, receive, send)
                        return
                    path = scope["path"].rstrip("/")
                    method = scope["method"]
                    allowed = (
                        method == "GET"
                        and path
                        in {
                            "/health",
                            "/api/v1/courses",
                            "/api/v1/agents/templates",
                            "/api/v1/agents/instances",
                            "/api/v1/agents/workflows",
                            f"/api/v1/agents/instances/{agent.id}",
                            f"/api/v1/agents/workflows/{workflow.id}",
                        }
                        or method == "PUT"
                        and path
                        in {
                            f"/api/v1/agents/instances/{agent.id}",
                            f"/api/v1/agents/workflows/{workflow.id}",
                        }
                        or method == "POST"
                        and path
                        in {
                            "/api/v1/agents/workflows/preview",
                            "/api/v1/chat/send-stream",
                            f"/api/v1/agents/workflows/{workflow.id}/publish",
                        }
                    )
                    if not allowed:
                        await JSONResponse({"detail": "Fixture route denied"}, status_code=403)(scope, receive, send)
                        return
                    scope = {
                        **scope,
                        "headers": [(k, v) for k, v in scope["headers"] if k.lower() != b"authorization"]
                        + [(b"authorization", b"Bearer " + token)],
                    }
                elif scope["type"] == "websocket":
                    await send({"type": "websocket.close", "code": 1008})
                    return
                try:
                    await app(scope, receive, send)
                except Exception as exc:
                    # Starlette sends a generic 500 before re-raising. Suppress
                    # credential-bearing SDK diagnostics in Uvicorn tracebacks.
                    print(json.dumps({"event": "fixture_request_failed", "error_type": type(exc).__name__}), flush=True)

        frontend = Path(__file__).resolve().parents[2] / "frontend"
        name = f"live-canvas-{uuid4().hex[:8]}"
        html_name, entry_name, config_name = f"{name}.html", f"{name}.tsx", f"{name}.config.ts"
        files = {
            html_name: f'<html><head><meta charset="utf-8"><title>EduAI 真实画布联调</title></head><body style="margin:0"><div id="root"></div><script type="module" src="/{entry_name}"></script></body></html>',
            entry_name: "import React from 'react'; import {createRoot} from 'react-dom/client'; import {ConfigProvider} from 'antd'; import 'antd/dist/reset.css'; import AgentBuilder from './src/pages/AgentBuilder'; createRoot(document.getElementById('root')!).render(<ConfigProvider><div style={{padding:16}}><AgentBuilder/></div></ConfigProvider>);",
            config_name: f"import {{mergeConfig}} from 'vite'; import base from './vite.config'; export default mergeConfig(base, {{server:{{host:'127.0.0.1',port:{args.frontend_port},strictPort:true,proxy:{{'/api':{{target:'http://127.0.0.1:{args.port}',changeOrigin:true}}}}}}}});",
        }
        for filename, contents in files.items():
            path = frontend / filename
            with path.open("x", encoding="utf-8") as handle:
                handle.write(contents)
            owned_files.append((path, hashlib.sha256(path.read_bytes()).digest()))
        print(
            json.dumps(
                {
                    "fixture": "ready",
                    "url": f"http://127.0.0.1:{args.frontend_port}/{html_name}",
                    "vite_config": str(frontend / config_name),
                    "schema": schema,
                    "expires_after_seconds": args.seconds,
                    "started_utc": datetime.now(timezone.utc).isoformat(),
                },
                ensure_ascii=False,
            ),
            flush=True,
        )
        fixture = LoopbackFixture()
        server = uvicorn.Server(
            uvicorn.Config(
                fixture,
                host="127.0.0.1",
                port=args.port,
                log_level="warning",
                access_log=False,
                timeout_graceful_shutdown=10,
            )
        )
        fixture.server = server

        async def stop_later():
            await asyncio.sleep(args.seconds)
            server.should_exit = True

        timer = asyncio.create_task(stop_later())
        await server.serve()
    finally:
        if timer:
            timer.cancel()
        if previous is None:
            app.dependency_overrides.pop(get_db, None)
        else:
            app.dependency_overrides[get_db] = previous
        cleanup_complete = True
        try:
            if created:
                assert re.fullmatch(r"codex_ui_[0-9a-f]{32}", schema)
                async with engine.begin() as db:
                    await db.execute(text(f'DROP SCHEMA "{schema}" CASCADE'))
        except Exception:
            cleanup_complete = False
        finally:
            await engine.dispose()
            for path, digest in owned_files:
                try:
                    if path.is_file():
                        if hashlib.sha256(path.read_bytes()).digest() == digest:
                            path.unlink()
                        else:
                            cleanup_complete = False
                except OSError:
                    cleanup_complete = False
        print(json.dumps({"fixture": "stopped", "cleanup_complete": cleanup_complete}), flush=True)
        if not cleanup_complete:
            raise RuntimeError("fixture_cleanup_incomplete")


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--port", type=int, default=8015)
    parser.add_argument("--frontend-port", type=int, default=5181)
    parser.add_argument("--model", default="glm-4")
    parser.add_argument("--seconds", type=int, default=900)
    args = parser.parse_args()
    if not 1 <= args.seconds <= 1800:
        parser.error("fixture duration must be between 1 and 1800 seconds")
    try:
        asyncio.run(serve(args))
    except Exception as exc:
        print(json.dumps({"fixture": "failed", "error_type": type(exc).__name__}), flush=True)
        raise SystemExit(1) from None
