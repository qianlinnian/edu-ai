import asyncio
from dataclasses import asdict

from fastapi import APIRouter, Depends, HTTPException
from pydantic import BaseModel, ConfigDict, Field, field_validator
from sqlalchemy import desc, select, update
from sqlalchemy.ext.asyncio import AsyncSession

from agent_core.factory import PUBLICATION_KEYS
from agent_core.config import AgentConfig
from agent_core.graph_runtime import WorkflowAgent
from core.agent_capability import get_published_course_agent_capability
from core.course_helpers import get_course_or_404
from core.database import get_db
from core.permissions import ensure_course_access, ensure_course_manager
from core.security import get_current_user
from models.agent import (
    AgentInstance,
    AgentTemplate,
    AgentWorkflow,
    build_agent_runtime_config_from_workflow,
    infer_llm_provider_from_model,
    validate_workflow_dag,
)
from models.course import Course, Enrollment
from models.chat import ChatSession
from models.user import User, UserRole

router = APIRouter()


class AgentInstanceCreate(BaseModel):
    template_id: int | None = Field(default=None, ge=1)
    course_id: int = Field(ge=1)
    name: str = Field(min_length=1, max_length=200)
    description: str | None = None
    system_prompt: str = Field(min_length=1)
    config: dict = Field(default_factory=dict)
    tools: list[str] = Field(default_factory=list)
    llm_provider: str = Field(default="dashscope", min_length=1, max_length=50)
    llm_model: str = Field(default="qwen-max", min_length=1, max_length=100)


class AgentInstanceUpdate(BaseModel):
    template_id: int | None = Field(default=None, ge=1)
    course_id: int | None = Field(default=None, ge=1)
    name: str | None = Field(default=None, min_length=1, max_length=200)
    description: str | None = None
    system_prompt: str | None = Field(default=None, min_length=1)
    config: dict | None = None
    tools: list[str] | None = None
    llm_provider: str | None = Field(default=None, min_length=1, max_length=50)
    llm_model: str | None = Field(default=None, min_length=1, max_length=100)
    is_active: bool | None = None

    @field_validator("course_id")
    @classmethod
    def course_cannot_be_null(cls, value):
        if value is None:
            raise ValueError("course_id cannot be null; omit it to keep the current course")
        return value


class AgentInstanceResponse(BaseModel):
    id: int
    name: str
    description: str | None
    course_id: int
    llm_provider: str
    llm_model: str
    is_active: bool
    published_node_types: list[str] | None = None
    published_workflow_id: int | None = None

    model_config = ConfigDict(from_attributes=True)


class AgentWorkflowCreate(BaseModel):
    agent_id: int = Field(ge=1)
    name: str = Field(min_length=1, max_length=200)
    description: str | None = None
    workflow_dag: dict = Field(default_factory=dict)


class AgentWorkflowUpdate(BaseModel):
    name: str | None = Field(default=None, min_length=1, max_length=200)
    description: str | None = None
    workflow_dag: dict | None = None
    is_active: bool | None = None


class AgentWorkflowResponse(BaseModel):
    id: int
    agent_id: int
    name: str
    description: str | None
    workflow_dag: dict
    is_active: bool

    model_config = ConfigDict(from_attributes=True)


class WorkflowPreviewRequest(BaseModel):
    course_id: int = Field(ge=1)
    workflow_dag: dict
    message: str = Field(min_length=1, max_length=20000)
    system_prompt: str = Field(default="你是该课程的 AI 助手，请优先依据当前课程资料回答。", max_length=20000)


class CourseAgentCapabilityResponse(BaseModel):
    course_id: int
    agent_id: int | None
    agent_name: str | None
    workflow_id: int | None
    enabled_node_types: list[str]
    can_chat: bool
    has_rag: bool
    has_grading: bool
    has_analytics: bool
    has_exercise: bool


def _validate_workflow_or_400(workflow_dag: dict, *, course_id: int, for_publish: bool) -> dict:
    validation = validate_workflow_dag(workflow_dag, course_id=course_id)
    errors = list(validation["errors"])
    if for_publish:
        errors.extend(validation["publish_errors"])
    if errors:
        raise HTTPException(status_code=400, detail="Workflow validation failed: " + "; ".join(errors))
    return validation


def _apply_workflow_publication(agent: AgentInstance, workflow: AgentWorkflow) -> None:
    runtime_config = build_agent_runtime_config_from_workflow(workflow.workflow_dag, course_id=agent.course_id)
    config = dict(agent.config or {})
    config.pop("legacy_node_types", None)
    config.update(
        {
            "agent_type": runtime_config["agent_type"],
            "workflow_mode": runtime_config["workflow_mode"],
            "runtime_note": runtime_config["runtime_note"],
            "top_k": runtime_config["top_k"],
            "similarity_threshold": runtime_config["similarity_threshold"],
            "workflow_summary": runtime_config["workflow_summary"],
            "workflow_mapping": runtime_config["workflow_mapping"],
            "workflow_dag": runtime_config["workflow_dag"],
            "workflow_id": workflow.id,
            "published_agent_config": {
                "system_prompt": agent.system_prompt,
                "llm_provider": runtime_config["llm_provider"],
                "llm_model": runtime_config["llm_model"],
                "temperature": config.get("temperature", 0.7),
                "max_tokens": config.get("max_tokens", 2048),
            },
        }
    )
    agent.config = config
    agent.tools = runtime_config["tools"]
    agent.llm_provider = runtime_config["llm_provider"]
    agent.llm_model = runtime_config["llm_model"]
    agent.is_active = True


async def _freeze_legacy_publication(db: AsyncSession, agent: AgentInstance) -> None:
    """Freeze historical published values before allowing their first draft edit."""
    config = dict(agent.config or {})
    if config.get("workflow_mode") != "mapped_qa_pipeline" or config.get("published_agent_config"):
        return
    workflow = (await db.execute(select(AgentWorkflow).where(
        AgentWorkflow.agent_id == agent.id, AgentWorkflow.is_active.is_(True),
    ).order_by(desc(AgentWorkflow.created_at), desc(AgentWorkflow.id)).limit(1))).scalar_one_or_none()
    summary = config.get("workflow_summary") or {}
    counts = summary.get("node_type_counts") if isinstance(summary, dict) else None
    if workflow is None:
        node_types = []
    elif isinstance(counts, dict):
        node_types = [kind for kind, count in counts.items() if count]
    else:
        dag = workflow.workflow_dag if workflow is not None else {}
        node_types = [node["data"]["nodeType"] for node in dag.get("nodes", [])
                      if isinstance(node, dict) and isinstance(node.get("data"), dict) and node["data"].get("nodeType")]
    config["published_agent_config"] = {
        "system_prompt": agent.system_prompt, "llm_provider": agent.llm_provider, "llm_model": agent.llm_model,
        "tools": list(agent.tools or []), "top_k": config.get("top_k", 5),
        "similarity_threshold": config.get("similarity_threshold"),
        "temperature": config.get("temperature", 0.7), "max_tokens": config.get("max_tokens", 2048),
    }
    config["legacy_node_types"] = sorted(set(node_types))
    config["workflow_id"] = workflow.id if workflow is not None else None
    agent.config = config


async def _get_template_or_404(db: AsyncSession, template_id: int) -> AgentTemplate:
    result = await db.execute(select(AgentTemplate).where(AgentTemplate.id == template_id))
    template = result.scalar_one_or_none()
    if not template:
        raise HTTPException(status_code=404, detail="Agent template not found")
    return template


async def _get_agent_or_404(db: AsyncSession, agent_id: int, *, for_update: bool = False) -> AgentInstance:
    statement = select(AgentInstance).where(AgentInstance.id == agent_id)
    if for_update:
        statement = statement.with_for_update().execution_options(populate_existing=True)
    result = await db.execute(statement)
    agent = result.scalar_one_or_none()
    if not agent:
        raise HTTPException(status_code=404, detail="Agent not found")
    return agent


async def _get_agent_by_course(db: AsyncSession, *, course_id: int) -> AgentInstance | None:
    result = await db.execute(
        select(AgentInstance)
        .where(AgentInstance.course_id == course_id)
        .order_by(AgentInstance.is_active.desc(), desc(AgentInstance.updated_at), desc(AgentInstance.id))
        .limit(1)
    )
    return result.scalar_one_or_none()


async def _lock_binding_courses(db: AsyncSession, course_ids: set[int]) -> dict[int, Course]:
    rows = (await db.execute(select(Course).where(Course.id.in_(course_ids)).order_by(Course.id)
                            .with_for_update(key_share=True).execution_options(populate_existing=True))).scalars().all()
    courses = {course.id: course for course in rows}
    if set(courses) != course_ids:
        raise HTTPException(status_code=404, detail="Course not found")
    return courses


async def _get_workflow_or_404(db: AsyncSession, workflow_id: int) -> AgentWorkflow:
    result = await db.execute(select(AgentWorkflow).where(AgentWorkflow.id == workflow_id))
    workflow = result.scalar_one_or_none()
    if not workflow:
        raise HTTPException(status_code=404, detail="Agent workflow not found")
    return workflow


def _normalize_agent_llm_payload(payload: dict) -> dict:
    next_payload = dict(payload)
    model = next_payload.get("llm_model")
    if isinstance(model, str) and model.strip():
        next_payload["llm_provider"] = infer_llm_provider_from_model(model)
    return next_payload


@router.get("/templates")
async def list_templates(db: AsyncSession = Depends(get_db, scope="function"), user: User = Depends(get_current_user)):
    if user.role not in {UserRole.TEACHER, UserRole.ADMIN}:
        raise HTTPException(status_code=403, detail="Teacher or admin access required")
    result = await db.execute(select(AgentTemplate).order_by(AgentTemplate.created_at.desc()))
    return result.scalars().all()


@router.post("/instances", response_model=AgentInstanceResponse)
async def create_agent(
    data: AgentInstanceCreate,
    db: AsyncSession = Depends(get_db, scope="function"),
    user: User = Depends(get_current_user),
):
    course = (await _lock_binding_courses(db, {data.course_id}))[data.course_id]
    ensure_course_manager(course=course, user=user)

    if data.template_id is not None:
        await _get_template_or_404(db, data.template_id)

    existing_agent = await _get_agent_by_course(db, course_id=data.course_id)
    if existing_agent is not None:
        raise HTTPException(
            status_code=409,
            detail=f"Course {data.course_id} already has an Agent. Reuse and update agent_id={existing_agent.id} instead.",
        )

    payload = _normalize_agent_llm_payload(data.model_dump())
    payload["config"] = {k: v for k, v in payload["config"].items() if k not in PUBLICATION_KEYS}
    payload["config"]["workflow_mode"] = "draft"
    agent = AgentInstance(**payload, created_by=user.id, is_active=False)
    db.add(agent)
    await db.flush()
    await db.commit()
    await db.refresh(agent)
    return agent


@router.get("/instances", response_model=list[AgentInstanceResponse])
async def list_agents(
    course_id: int | None = None,
    db: AsyncSession = Depends(get_db, scope="function"),
    user: User = Depends(get_current_user),
):
    query = select(AgentInstance)
    if course_id is not None:
        course = await get_course_or_404(db, course_id)
        await ensure_course_access(db, course=course, user=user)
        query = query.where(AgentInstance.course_id == course_id)
    elif user.role == UserRole.TEACHER:
        query = query.join(Course, AgentInstance.course_id == Course.id).where(Course.teacher_id == user.id)
    elif user.role == UserRole.STUDENT:
        query = query.join(Enrollment, Enrollment.course_id == AgentInstance.course_id).where(
            Enrollment.student_id == user.id
        )

    result = await db.execute(query.order_by(AgentInstance.created_at.desc()))
    return result.scalars().all()


@router.get("/instances/{agent_id}", response_model=AgentInstanceResponse)
async def get_agent(
    agent_id: int,
    db: AsyncSession = Depends(get_db, scope="function"),
    user: User = Depends(get_current_user),
):
    agent = await _get_agent_or_404(db, agent_id)
    course = await get_course_or_404(db, agent.course_id)
    await ensure_course_access(db, course=course, user=user)
    return agent


@router.put("/instances/{agent_id}", response_model=AgentInstanceResponse)
async def update_agent(
    agent_id: int,
    data: AgentInstanceUpdate,
    db: AsyncSession = Depends(get_db, scope="function"),
    user: User = Depends(get_current_user),
):
    payload = _normalize_agent_llm_payload(data.model_dump(exclude_unset=True))
    locked_courses = None
    if "course_id" in payload:
        original_course_id = (await db.execute(select(AgentInstance.course_id)
                              .where(AgentInstance.id == agent_id))).scalar_one_or_none()
        if original_course_id is None:
            raise HTTPException(status_code=404, detail="Agent not found")
        locked_courses = await _lock_binding_courses(db, {original_course_id, payload["course_id"]})
        agent = await _get_agent_or_404(db, agent_id, for_update=True)
        if agent.course_id != original_course_id:
            await db.rollback()
            raise HTTPException(status_code=409, detail="Agent course changed concurrently; refresh and retry")
        current_course = locked_courses[agent.course_id]
    else:
        agent = await _get_agent_or_404(db, agent_id, for_update=True)
        current_course = await get_course_or_404(db, agent.course_id)
    ensure_course_manager(course=current_course, user=user)
    if payload.get("is_active") is True and not agent.is_active:
        raise HTTPException(status_code=409, detail="Publish the Agent workflow to activate it")
    new_course_id = payload.get("course_id")
    if new_course_id is not None and new_course_id != agent.course_id:
        new_course = locked_courses[new_course_id]
        ensure_course_manager(course=new_course, user=user)
        existing_agent = await _get_agent_by_course(db, course_id=new_course_id)
        if existing_agent is not None and existing_agent.id != agent.id:
            raise HTTPException(
                status_code=409,
                detail=f"Course {new_course_id} already has an Agent. Reassigning this agent would create duplicates.",
            )
        has_workflow = (await db.execute(select(AgentWorkflow.id).where(AgentWorkflow.agent_id == agent.id).limit(1))).scalar_one_or_none()
        has_session = (await db.execute(select(ChatSession.id).where(ChatSession.agent_id == agent.id).limit(1))).scalar_one_or_none()
        if agent.is_active or (agent.config or {}).get("workflow_mode") != "draft" or has_workflow is not None or has_session is not None:
            raise HTTPException(status_code=409, detail="Only an empty inactive draft Agent can change course; create a new Agent to preserve course history")

    await _freeze_legacy_publication(db, agent)

    template_id = payload.get("template_id")
    if template_id is not None:
        await _get_template_or_404(db, template_id)

    if "config" in payload:
        draft = {k: v for k, v in (payload["config"] or {}).items() if k not in PUBLICATION_KEYS}
        draft.update({k: v for k, v in (agent.config or {}).items() if k in PUBLICATION_KEYS})
        payload["config"] = draft
    if new_course_id is not None and new_course_id != agent.course_id:
        payload["config"] = {k: v for k, v in (payload.get("config", agent.config) or {}).items()
                             if k not in PUBLICATION_KEYS}
        payload["is_active"] = False
        payload["config"]["workflow_mode"] = "draft"

    for field, value in payload.items():
        setattr(agent, field, value)

    await db.flush()
    await db.commit()
    await db.refresh(agent)
    return agent


@router.post("/workflows/preview")
async def preview_workflow(
    data: WorkflowPreviewRequest,
    db: AsyncSession = Depends(get_db, scope="function"),
    user: User = Depends(get_current_user),
):
    course = await get_course_or_404(db, data.course_id)
    ensure_course_manager(course=course, user=user)
    _validate_workflow_or_400(data.workflow_dag, course_id=data.course_id, for_publish=True)
    config = AgentConfig(course_id=data.course_id, system_prompt=data.system_prompt)
    runner = WorkflowAgent(config, data.workflow_dag, context={"db": db, "user": user})
    try:
        async with asyncio.timeout(90):
            result = await runner.run(data.message)
    except TimeoutError:
        raise HTTPException(status_code=504, detail="Workflow preview timed out") from None
    except Exception:
        raise HTTPException(status_code=502, detail="Workflow execution failed; check node configuration and model service") from None
    return {"response": result["response"], "trace": result["trace"], "node_outputs": result["node_outputs"]}


@router.post("/instances/{agent_id}/publish", response_model=AgentInstanceResponse)
async def publish_agent(
    agent_id: int,
    db: AsyncSession = Depends(get_db, scope="function"),
    user: User = Depends(get_current_user),
):
    agent = await _get_agent_or_404(db, agent_id, for_update=True)
    course = await get_course_or_404(db, agent.course_id)
    ensure_course_manager(course=course, user=user)

    workflow_result = await db.execute(
        select(AgentWorkflow)
        .where(AgentWorkflow.agent_id == agent.id)
        .order_by(AgentWorkflow.is_active.desc(), desc(AgentWorkflow.created_at))
        .limit(1)
        .with_for_update()
    )
    workflow = workflow_result.scalar_one_or_none()
    if workflow is None:
        raise HTTPException(status_code=409, detail="Agent workflow is required before publishing")

    _validate_workflow_or_400(workflow.workflow_dag, course_id=agent.course_id, for_publish=True)
    _apply_workflow_publication(agent, workflow)
    await db.execute(update(AgentWorkflow).where(AgentWorkflow.agent_id == agent.id).values(is_active=False))
    workflow.is_active = True
    await db.flush()
    await db.commit()
    await db.refresh(agent)
    return agent


@router.post("/workflows", response_model=AgentWorkflowResponse)
async def create_workflow(
    data: AgentWorkflowCreate,
    db: AsyncSession = Depends(get_db, scope="function"),
    user: User = Depends(get_current_user),
):
    agent = await _get_agent_or_404(db, data.agent_id, for_update=True)
    course = await get_course_or_404(db, agent.course_id)
    ensure_course_manager(course=course, user=user)
    _validate_workflow_or_400(data.workflow_dag, course_id=agent.course_id, for_publish=False)

    workflow = AgentWorkflow(**data.model_dump(), is_active=False)
    db.add(workflow)
    await db.flush()
    await db.commit()
    await db.refresh(workflow)
    return workflow


@router.get("/workflows", response_model=list[AgentWorkflowResponse])
async def list_workflows(
    agent_id: int,
    db: AsyncSession = Depends(get_db, scope="function"),
    user: User = Depends(get_current_user),
):
    agent = await _get_agent_or_404(db, agent_id)
    course = await get_course_or_404(db, agent.course_id)
    ensure_course_manager(course=course, user=user)

    result = await db.execute(
        select(AgentWorkflow).where(AgentWorkflow.agent_id == agent_id).order_by(AgentWorkflow.created_at.desc())
    )
    return result.scalars().all()


@router.get("/workflows/{workflow_id}", response_model=AgentWorkflowResponse)
async def get_workflow(
    workflow_id: int,
    db: AsyncSession = Depends(get_db, scope="function"),
    user: User = Depends(get_current_user),
):
    workflow = await _get_workflow_or_404(db, workflow_id)
    agent = await _get_agent_or_404(db, workflow.agent_id)
    course = await get_course_or_404(db, agent.course_id)
    ensure_course_manager(course=course, user=user)
    return workflow


@router.get("/capability", response_model=CourseAgentCapabilityResponse)
async def get_course_agent_capability(
    course_id: int,
    db: AsyncSession = Depends(get_db, scope="function"),
    user: User = Depends(get_current_user),
):
    course = await get_course_or_404(db, course_id)
    await ensure_course_access(db, course=course, user=user)
    capability = await get_published_course_agent_capability(db, course_id=course_id)
    return asdict(capability)


@router.put("/workflows/{workflow_id}", response_model=AgentWorkflowResponse)
async def update_workflow(
    workflow_id: int,
    data: AgentWorkflowUpdate,
    db: AsyncSession = Depends(get_db, scope="function"),
    user: User = Depends(get_current_user),
):
    workflow = await _get_workflow_or_404(db, workflow_id)
    agent = await _get_agent_or_404(db, workflow.agent_id, for_update=True)
    await db.refresh(workflow)
    course = await get_course_or_404(db, agent.course_id)
    ensure_course_manager(course=course, user=user)
    await _freeze_legacy_publication(db, agent)

    payload = data.model_dump(exclude_unset=True)
    if "is_active" in payload:
        raise HTTPException(status_code=409, detail="Use the workflow publication endpoint to change active versions")
    if "workflow_dag" in payload:
        _validate_workflow_or_400(payload["workflow_dag"], course_id=agent.course_id, for_publish=False)

    for field, value in payload.items():
        setattr(workflow, field, value)

    await db.flush()
    await db.commit()
    await db.refresh(workflow)
    return workflow


@router.post("/workflows/{workflow_id}/publish", response_model=AgentWorkflowResponse)
async def publish_workflow(
    workflow_id: int,
    db: AsyncSession = Depends(get_db, scope="function"),
    user: User = Depends(get_current_user),
):
    workflow = await _get_workflow_or_404(db, workflow_id)
    agent = await _get_agent_or_404(db, workflow.agent_id, for_update=True)
    await db.refresh(workflow)
    course = await get_course_or_404(db, agent.course_id)
    ensure_course_manager(course=course, user=user)
    _validate_workflow_or_400(workflow.workflow_dag, course_id=agent.course_id, for_publish=True)

    await db.execute(
        update(AgentWorkflow).where(AgentWorkflow.agent_id == agent.id).values(is_active=False)
    )
    workflow.is_active = True
    _apply_workflow_publication(agent, workflow)

    await db.flush()
    await db.commit()
    await db.refresh(workflow)
    return workflow
