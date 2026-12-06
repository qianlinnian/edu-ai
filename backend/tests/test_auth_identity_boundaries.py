"""Normal HTTP authentication against real relational storage and signed JWTs."""

from datetime import datetime, timedelta, timezone
import asyncio
import json
import threading
from types import SimpleNamespace

from fastapi import FastAPI
import httpx
from jose import jwt
import pytest
from sqlalchemy import select
from sqlalchemy.exc import IntegrityError

from api.routes import auth
from backend.tests.sqlite_support import AsyncSessionAdapter, memory_database
from core.database import get_db
from core import security
from models.user import User, UserRole


@pytest.fixture
def identity(monkeypatch):
    # Never sign test tokens with the configured application signing key.
    monkeypatch.setattr(
        security,
        "settings",
        SimpleNamespace(
            SECRET_KEY="isolated-auth-boundary-test-key",
            ACCESS_TOKEN_EXPIRE_MINUTES=30,
        ),
    )
    engine, sessions = memory_database()
    app = FastAPI()
    app.include_router(auth.router, prefix="/auth")

    @app.get("/ping")
    async def ping():
        return {"ok": True}

    async def database():
        with sessions() as db:
            try:
                yield AsyncSessionAdapter(db)
                db.commit()
            except BaseException:
                db.rollback()
                raise

    app.dependency_overrides[get_db] = database
    yield SimpleNamespace(app=app, sessions=sessions)
    engine.dispose()


def payload(**changes):
    return {
        "username": "new-user",
        "email": "new@example.com",
        "full_name": "New User",
        "password": "test-password",
        **changes,
    }


def seed(identity, *, role=UserRole.STUDENT, active=True, password="old"):
    with identity.sessions() as db:
        user = User(
            username="existing",
            email="existing@example.com",
            full_name="Existing User",
            hashed_password=security.hash_password(password),
            role=role,
            is_active=active,
        )
        db.add(user)
        db.commit()
        return user.id


def client(identity):
    return httpx.AsyncClient(transport=httpx.ASGITransport(app=identity.app), base_url="http://test")


@pytest.mark.asyncio
async def test_anonymous_registration_cannot_create_admin(identity):
    async with client(identity) as http:
        response = await http.post("/auth/register", json=payload(role="admin"))
    assert response.status_code == 422
    with identity.sessions() as db:
        assert db.scalar(select(User.id)) is None


@pytest.mark.asyncio
@pytest.mark.parametrize("role", ["student", "teacher"])
async def test_self_service_roles_and_login_round_trip(identity, role):
    async with client(identity) as http:
        registered = await http.post("/auth/register", json=payload(role=role, is_active=False))
        assert registered.status_code == 200
        assert registered.json()["role"] == role
        assert "hashed_password" not in registered.json()
        login = await http.post("/auth/login", data={"username": "new-user", "password": "test-password"})
        assert login.status_code == 200
        me = await http.get("/auth/me", headers={"Authorization": "Bearer " + login.json()["access_token"]})
        assert me.status_code == 200 and me.json()["role"] == role


@pytest.mark.asyncio
async def test_disabled_account_cannot_login_or_reuse_previously_issued_token(identity):
    user_id = seed(identity)
    async with client(identity) as http:
        login = await http.post("/auth/login", data={"username": "existing", "password": "old"})
        assert login.status_code == 200  # Historical short passwords still work.
        headers = {"Authorization": "Bearer " + login.json()["access_token"]}
        assert (await http.get("/auth/me", headers=headers)).status_code == 200
        with identity.sessions() as db:
            db.get(User, user_id).is_active = False
            db.commit()
        disabled = await http.post("/auth/login", data={"username": "existing", "password": "old"})
        bad_password = await http.post("/auth/login", data={"username": "existing", "password": "wrong"})
        missing = await http.post("/auth/login", data={"username": "absent", "password": "wrong"})
        assert disabled.status_code == bad_password.status_code == missing.status_code == 401
        assert disabled.json() == bad_password.json() == missing.json()
        assert (await http.get("/auth/me", headers=headers)).status_code == 401


@pytest.mark.asyncio
@pytest.mark.parametrize("role,claimed_role", [(UserRole.ADMIN, "student"), (UserRole.STUDENT, "admin")])
async def test_existing_roles_still_authenticate_and_role_comes_from_database(identity, role, claimed_role):
    user_id = seed(identity, role=role)
    # Untrusted role claims cannot replace the persisted role.
    token = security.create_access_token({"sub": str(user_id), "role": claimed_role})
    async with client(identity) as http:
        response = await http.get("/auth/me", headers={"Authorization": "Bearer " + token})
        assert response.status_code == 200 and response.json()["role"] == role.value


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "claims",
    [
        {},
        {"exp": 9999999999},
        {"sub": "1"},
        {"sub": "1", "exp": None},
        {"sub": "1", "exp": []},
        {"sub": "1", "exp": {}},
        {"sub": "abc"},
        {"sub": "-1"},
        {"sub": "0"},
        {"sub": "01"},
        {"sub": "١"},
        {"sub": "2147483648"},
        {"sub": "9" * 100},
        {"sub": []},
        {"sub": "1", "exp": 0},
    ],
)
async def test_invalid_signed_claims_are_401_instead_of_500(identity, claims):
    seed(identity)
    data = {"exp": datetime.now(timezone.utc) + timedelta(minutes=1), **claims}
    if claims == {}:
        data.pop("exp")
    elif claims == {"sub": "1"}:
        data.pop("exp")
    token = jwt.encode(data, security.settings.SECRET_KEY, algorithm=security.ALGORITHM)
    async with client(identity) as http:
        response = await http.get("/auth/me", headers={"Authorization": "Bearer " + token})
    assert response.status_code == 401
    assert response.headers["www-authenticate"] == "Bearer"


@pytest.mark.asyncio
async def test_unknown_user_expiry_and_invalid_signature_are_401(identity):
    seed(identity)
    tokens = [
        security.create_access_token({"sub": "99999"}),
        security.create_access_token({"sub": "1"}, expires_delta=timedelta(seconds=-1)),
        jwt.encode({"sub": "1", "exp": 9999999999}, "different-test-key", algorithm="HS256"),
    ]
    async with client(identity) as http:
        for token in tokens:
            assert (await http.get("/auth/me", headers={"Authorization": "Bearer " + token})).status_code == 401


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "changes",
    [
        {"password": "short"},
        {"password": "x" * 73},
        {"password": "汉" * 25},
        {"username": " "},
        {"username": "x" * 51},
        {"full_name": " "},
        {"full_name": "x" * 101},
        {"email": "x" * 64 + "@" + "d" * 40 + ".com"},
        {"password": "valid\x00password"},
        {"username": "bad\x00name"},
        {"full_name": "bad\x00name"},
        {"password": "valid\ud800password"},
    ],
)
async def test_new_registration_fits_storage_and_bcrypt_boundaries(identity, changes):
    async with client(identity) as http:
        response = await http.post(
            "/auth/register", content=json.dumps(payload(**changes)), headers={"Content-Type": "application/json"}
        )
        assert response.status_code == 422


@pytest.mark.asyncio
@pytest.mark.parametrize("changes", [{"password": "secret" * 20}, {"username": 123}, {"role": "admin"}])
async def test_registration_validation_does_not_echo_password_or_request_body(identity, changes):
    data = payload(**changes)
    async with client(identity) as http:
        response = await http.post("/auth/register", json=data)
    assert response.status_code == 422
    assert data["password"] not in response.text
    assert all(set(error) == {"type", "loc", "msg"} for error in response.json()["detail"])


@pytest.mark.asyncio
async def test_invalid_login_password_text_is_generic_401(identity):
    seed(identity)
    async with client(identity) as http:
        response = await http.post("/auth/login", data={"username": "existing", "password": "bad\x00password"})
        assert response.status_code == 401
        assert response.json() == {"detail": "用户名或密码错误"}


@pytest.mark.asyncio
@pytest.mark.parametrize("operation", ["register", "login"])
async def test_password_work_does_not_block_unrelated_http_requests(identity, monkeypatch, operation):
    if operation == "login":
        seed(identity)
    entered, release = threading.Event(), threading.Event()

    def slow_password_work(*args):
        entered.set()
        if not release.wait(5):
            raise RuntimeError("Password work blocked the event loop")
        return "unused-test-hash" if operation == "register" else True

    monkeypatch.setattr(auth, "hash_password" if operation == "register" else "verify_password", slow_password_work)
    async with client(identity) as http:
        request = asyncio.create_task(
            http.post("/auth/register", json=payload())
            if operation == "register"
            else http.post("/auth/login", data={"username": "existing", "password": "old"})
        )
        try:
            assert await asyncio.to_thread(entered.wait, 3)
            assert not request.done()
            assert (await asyncio.wait_for(http.get("/ping"), timeout=1)).status_code == 200
        finally:
            release.set()
            response = await asyncio.wait_for(request, timeout=5)
        assert response.status_code == 200


@pytest.mark.asyncio
async def test_bcrypt_byte_limit_is_inclusive_and_old_long_passwords_are_compatible(identity):
    async with client(identity) as http:
        assert (await http.post("/auth/register", json=payload(password="汉" * 24))).status_code == 200
        assert (await http.post("/auth/login", data={"username": "new-user", "password": "汉" * 24})).status_code == 200
    seed(identity, password="x" * 73)
    async with client(identity) as http:
        assert (await http.post("/auth/login", data={"username": "existing", "password": "x" * 73})).status_code == 200


@pytest.mark.asyncio
async def test_registration_colliding_with_two_different_accounts_is_handled(identity):
    seed(identity)
    async with client(identity) as http:
        assert (await http.post("/auth/register", json=payload())).status_code == 200
        duplicate = await http.post("/auth/register", json=payload(username="existing"))
        assert duplicate.status_code == 400


@pytest.mark.asyncio
async def test_unrelated_database_integrity_error_is_not_misreported(identity):
    class BrokenDatabase:
        async def execute(self, query):
            return SimpleNamespace(scalar_one_or_none=lambda: None)

        def add(self, value):
            pass

        async def flush(self):
            raise IntegrityError("insert", {}, Exception("unrelated integrity error"))

        async def rollback(self):
            self.rolled_back = True

    db = BrokenDatabase()
    with pytest.raises(IntegrityError):
        await auth.register(auth.UserRegister(**payload()), db)
    assert db.rolled_back
