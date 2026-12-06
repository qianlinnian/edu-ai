from typing import Literal

from fastapi import APIRouter, Depends, HTTPException
from fastapi.exceptions import RequestValidationError
from fastapi.routing import APIRoute
from fastapi.security import OAuth2PasswordRequestForm
from starlette.concurrency import run_in_threadpool
from starlette.responses import JSONResponse
from sqlalchemy.ext.asyncio import AsyncSession
from sqlalchemy import select
from sqlalchemy.exc import IntegrityError
from pydantic import BaseModel, EmailStr, Field, field_validator
from core.database import get_db
from core.security import hash_password, verify_password, create_access_token, get_current_user
from models.user import User, UserRole


class CredentialRoute(APIRoute):
    def get_route_handler(self):
        handler = super().get_route_handler()

        async def safe_validation(request):
            try:
                return await handler(request)
            except RequestValidationError as exc:
                # Pydantic's default `input` can contain the entire credential
                # body, including passwords even when another field is invalid.
                errors = [{key: error[key] for key in ("type", "loc", "msg")} for error in exc.errors()]
                return JSONResponse({"detail": errors}, status_code=422)

        return safe_validation


router = APIRouter(route_class=CredentialRoute)


def _valid_text(value: str) -> bool:
    try:
        value.encode("utf-8")
    except UnicodeEncodeError:
        return False
    return "\x00" not in value


class UserRegister(BaseModel):
    username: str = Field(min_length=1, max_length=50)
    email: EmailStr = Field(max_length=100)
    password: str = Field(min_length=6)
    full_name: str = Field(min_length=1, max_length=100)
    # Self-service enrollment is distinct from privileged account provisioning.
    role: Literal[UserRole.STUDENT, UserRole.TEACHER] = UserRole.STUDENT

    @field_validator("username", "full_name", "password")
    @classmethod
    def supported_text(cls, value: str) -> str:
        if not _valid_text(value):
            raise ValueError("字段包含不支持的字符")
        return value

    @field_validator("password")
    @classmethod
    def password_fits_bcrypt(cls, value: str) -> str:
        if len(value.encode("utf-8")) > 72:
            raise ValueError("密码不能超过 72 个 UTF-8 字节")
        return value

    @field_validator("username", "full_name")
    @classmethod
    def name_is_not_blank(cls, value: str) -> str:
        if not value.strip():
            raise ValueError("名称不能为空")
        return value


class UserResponse(BaseModel):
    id: int
    username: str
    email: str
    full_name: str
    role: UserRole

    model_config = {"from_attributes": True}


class TokenResponse(BaseModel):
    access_token: str
    token_type: str = "bearer"
    user: UserResponse


def _is_user_identity_conflict(error: IntegrityError) -> bool:
    original = error.orig
    # asyncpg's SQLAlchemy adapter retains the structured server error as cause.
    cause = getattr(original, "__cause__", None)
    constraint = getattr(cause, "constraint_name", None) or getattr(
        getattr(original, "diag", None), "constraint_name", None
    )
    if getattr(original, "sqlstate", None) == "23505":
        return constraint in {"ix_users_username", "ix_users_email", "users_username_key", "users_email_key"}
    # Real SQLite constraints are used by offline relational tests.
    return getattr(original, "sqlite_errorname", None) == "SQLITE_CONSTRAINT_UNIQUE" and str(original) in {
        "UNIQUE constraint failed: users.username",
        "UNIQUE constraint failed: users.email",
    }


@router.post("/register", response_model=UserResponse)
async def register(data: UserRegister, db: AsyncSession = Depends(get_db, scope="function")):
    # Password work is CPU-bound. Do it off the event loop, before acquiring a
    # database connection; the unique indexes remain the final admission gate.
    hashed_password = await run_in_threadpool(hash_password, data.password)
    # 检查用户名/邮箱是否已存在
    result = await db.execute(
        select(User.id).where((User.username == data.username) | (User.email == data.email)).limit(1)
    )
    if result.scalar_one_or_none() is not None:
        raise HTTPException(status_code=400, detail="用户名或邮箱已存在")

    user = User(
        username=data.username,
        email=data.email,
        hashed_password=hashed_password,
        full_name=data.full_name,
        role=data.role,
    )
    db.add(user)
    try:
        await db.flush()
        await db.commit()
    except IntegrityError as exc:
        await db.rollback()
        if _is_user_identity_conflict(exc):
            raise HTTPException(status_code=400, detail="用户名或邮箱已存在") from None
        raise
    await db.refresh(user)
    return user


@router.post("/login", response_model=TokenResponse)
async def login(form_data: OAuth2PasswordRequestForm = Depends(), db: AsyncSession = Depends(get_db, scope="function")):
    rejected = HTTPException(status_code=401, detail="用户名或密码错误", headers={"WWW-Authenticate": "Bearer"})
    if not _valid_text(form_data.password) or not _valid_text(form_data.username):
        raise rejected
    result = await db.execute(select(User).where(User.username == form_data.username))
    user = result.scalar_one_or_none()
    if not user or not user.is_active:
        raise rejected
    user_id, hashed_password = user.id, user.hashed_password
    await db.commit()  # Release the read transaction while password work queues.
    if not await run_in_threadpool(verify_password, form_data.password, hashed_password):
        raise rejected
    result = await db.execute(select(User).where(User.id == user_id).execution_options(populate_existing=True))
    user = result.scalar_one_or_none()
    # Recheck edits/deactivation that happened while bcrypt ran.
    if not user or not user.is_active or user.hashed_password != hashed_password:
        raise rejected

    token = create_access_token(data={"sub": str(user.id)})
    return TokenResponse(access_token=token, user=UserResponse.model_validate(user))


@router.get("/me", response_model=UserResponse)
async def get_me(current_user: User = Depends(get_current_user)):
    return current_user
