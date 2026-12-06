"""Real uniqueness races, using only disposable PostgreSQL schemas."""

import asyncio
import os
import threading

from fastapi import HTTPException
from fastapi.security import OAuth2PasswordRequestForm
import pytest
from sqlalchemy import func, select, text
from sqlalchemy.ext.asyncio import async_sessionmaker

from api.routes import auth
from backend.integration.test_agent_binding_concurrency import race
from backend.integration.test_learning_concurrency import legacy_state as legacy_state, async_engine
from models.user import User

pytestmark = pytest.mark.skipif(
    os.environ.get("EDUAI_TEST_POSTGRES") != "1", reason="Explicit PostgreSQL opt-in required"
)


@pytest.mark.asyncio
@pytest.mark.parametrize("conflict", ["username", "email"])
async def test_competing_registrations_have_one_winner_and_clean_loser_transaction(legacy_state, conflict):
    s = legacy_state
    engine = async_engine(s)
    sessions = async_sessionmaker(engine, expire_on_commit=False)
    first_payload = dict(
        username="race-first", email="race-first@example.com", full_name="First", password="test-password"
    )
    second_payload = {**first_payload, "username": "race-second", "email": "race-second@example.com"}
    second_payload[conflict] = first_payload[conflict]
    try:
        async with sessions() as first, sessions() as second:
            await race(
                first,
                lambda: auth.register(auth.UserRegister(**first_payload), first),
                lambda: auth.register(auth.UserRegister(**second_payload), second),
                expected_status=400,
                expected_detail="用户名或邮箱已存在",
            )
            # The unique-violation branch rolls back before returning its response.
            assert (await second.execute(text("SELECT 1"))).scalar_one() == 1
        with s.sessions() as db:
            assert db.scalar(select(func.count()).select_from(User).where(User.username.like("race-%"))) == 1
    finally:
        await engine.dispose()


@pytest.mark.asyncio
@pytest.mark.parametrize("mutation", ["deactivate", "password"])
async def test_login_releases_connection_and_rechecks_account_after_password_work(legacy_state, monkeypatch, mutation):
    s = legacy_state
    with s.sessions() as db:
        user = User(
            username="login-race",
            email="login-race@example.com",
            full_name="Test",
            hashed_password="original-test-hash",
        )
        db.add(user)
        db.commit()
        user_id = user.id
    engine = async_engine(s)
    sessions = async_sessionmaker(engine, expire_on_commit=False)
    entered, release = threading.Event(), threading.Event()

    def password_work(*args):
        entered.set()
        if not release.wait(5):
            raise RuntimeError("Password verification was not released")
        return True

    monkeypatch.setattr(auth, "verify_password", password_work)
    try:
        async with sessions() as db:
            login = asyncio.create_task(
                auth.login(OAuth2PasswordRequestForm(username="login-race", password="test"), db)
            )
            try:
                assert await asyncio.to_thread(entered.wait, 3)
                assert engine.pool.checkedout() == 0
                async with sessions() as editor:
                    user = await editor.get(User, user_id)
                    if mutation == "deactivate":
                        user.is_active = False
                    else:
                        user.hashed_password = "replacement-test-hash"
                    await editor.commit()
            finally:
                release.set()
                with pytest.raises(HTTPException) as exc:
                    await asyncio.wait_for(login, timeout=5)
                assert exc.value.status_code == 401
    finally:
        await engine.dispose()
