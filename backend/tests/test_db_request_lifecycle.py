import asyncio

import httpx
import pytest
from fastapi import Depends, FastAPI
from fastapi.routing import APIRoute
from starlette.requests import ClientDisconnect

from core import database
from core.streaming import ClosingStreamingResponse


class Session:
    def __init__(self, events, *, fail_commit=False):
        self.events = events
        self.fail_commit = fail_commit
        self.closed = False

    async def __aenter__(self):
        self.events.append("open")
        return self

    async def __aexit__(self, *args):
        self.closed = True
        self.events.append("close")

    async def commit(self):
        self.events.append("commit")
        if self.fail_commit:
            raise RuntimeError("injected commit failure")

    async def rollback(self):
        self.events.append("rollback")


@pytest.mark.asyncio
@pytest.mark.parametrize("fail_commit", [False, True])
async def test_function_scope_commits_before_success_response(monkeypatch, fail_commit):
    events = []
    session = Session(events, fail_commit=fail_commit)
    monkeypatch.setattr(database, "async_session", lambda: session)
    app = FastAPI()

    @app.post("/write")
    async def write(db=Depends(database.get_db, scope="function")):
        events.append("write")
        return {"created": True}

    async with httpx.AsyncClient(
        transport=httpx.ASGITransport(app=app, raise_app_exceptions=False), base_url="http://test"
    ) as client:
        response = await client.post("/write")
    assert response.status_code == (500 if fail_commit else 200)
    assert session.closed
    assert events[:3] == ["open", "write", "commit"]
    assert ("rollback" in events) is fail_commit


@pytest.mark.asyncio
async def test_stream_send_failure_closes_iterator_before_database(monkeypatch):
    events = []
    session = Session(events)
    monkeypatch.setattr(database, "async_session", lambda: session)
    app = FastAPI()

    @app.get("/stream")
    async def stream(db=Depends(database.get_db, scope="request")):
        async def body():
            try:
                assert not db.closed
                yield b"first"
                await asyncio.Event().wait()
            finally:
                assert not db.closed
                events.append("iterator_closed")

        return ClosingStreamingResponse(body())

    async def receive():
        await asyncio.Event().wait()

    async def send(message):
        if message["type"] == "http.response.body" and message.get("body"):
            raise OSError("injected disconnect")

    scope = {
        "type": "http",
        "asgi": {"version": "3.0", "spec_version": "2.4"},
        "method": "GET",
        "scheme": "http",
        "path": "/stream",
        "root_path": "",
        "raw_path": b"/stream",
        "query_string": b"",
        "headers": [],
        "client": ("127.0.0.1", 1234),
        "server": ("test", 80),
    }
    with pytest.raises(ClientDisconnect):
        await asyncio.wait_for(app(scope, receive, send), 1)
    assert events == ["open", "iterator_closed", "rollback", "close"]


def test_application_db_scopes_are_explicit():
    from main import app

    found_stream = False
    for route in app.routes:
        if not isinstance(route, APIRoute):
            continue
        for dependency in route.dependant.dependencies:
            if dependency.call is database.get_db:
                is_stream = route.path.endswith("/chat/send-stream")
                assert dependency.scope == ("request" if is_stream else "function"), route.path
                found_stream = found_stream or is_stream
    assert found_stream
