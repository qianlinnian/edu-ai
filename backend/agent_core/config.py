"""Shared runtime configuration for course agents."""

from dataclasses import dataclass, field


def published_model_settings(agent) -> dict:
    """Resolve model fields consistently for chat, grading, and exercise workers."""
    config = agent.config if isinstance(getattr(agent, "config", None), dict) else {}
    published = config.get("published_agent_config")
    published = published if isinstance(published, dict) else {}
    return {
        key: published[key] if key in published else getattr(agent, key, None)
        for key in ("system_prompt", "llm_provider", "llm_model")
    }


DEFAULT_QA_SYSTEM_PROMPT = (
    "You are the EduAI course assistant. Answer accurately, concisely, and with clear next steps."
)
DEFAULT_GRADING_SYSTEM_PROMPT = (
    "You are the EduAI grading assistant. Return structured grading output that can be rendered directly."
)


@dataclass
class AgentConfig:
    """Runtime configuration shared by all EduAI agents."""

    name: str = "EduAgent"
    course_id: int = 0
    system_prompt: str = DEFAULT_QA_SYSTEM_PROMPT
    llm_provider: str = "dashscope"
    llm_model: str = "qwen-max"
    temperature: float = 0.7
    max_tokens: int = 2048
    tools: list[str] = field(default_factory=list)
    top_k: int = 5
    similarity_threshold: float | None = None
