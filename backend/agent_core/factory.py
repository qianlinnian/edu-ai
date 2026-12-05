"""Resolve runtime configuration and choose the published execution engine."""

from math import isfinite

from agent_core.agent_base import QAAgent
from agent_core.config import AgentConfig, published_model_settings
from agent_core.graph_runtime import WorkflowAgent


PUBLICATION_KEYS = {
    "workflow_mode",
    "runtime_note",
    "workflow_dag",
    "workflow_id",
    "workflow_summary",
    "workflow_mapping",
    "published_agent_config",
    "legacy_node_types",
}


def _number(value, default, *, integer=False, low=0, high=16384):
    try:
        number = int(value) if integer else float(value)
        return number if isfinite(number) and low <= number <= high else default
    except (TypeError, ValueError, OverflowError):
        return default


def agent_config_from_instance(agent, *, course_id: int) -> AgentConfig:
    config = agent.config if isinstance(agent.config, dict) else {}
    published = config.get("published_agent_config") or {}
    model = published_model_settings(agent)
    return AgentConfig(
        name=agent.name,
        course_id=course_id,
        system_prompt=model["system_prompt"],
        llm_provider=model["llm_provider"],
        llm_model=model["llm_model"],
        tools=list(published.get("tools", agent.tools) or []),
        temperature=_number(published.get("temperature", config.get("temperature")), 0.7, high=2),
        max_tokens=_number(published.get("max_tokens", config.get("max_tokens")), 2048, integer=True, low=1),
        top_k=_number(published.get("top_k", config.get("top_k")), 5, integer=True, low=1, high=50),
        similarity_threshold=_number(
            published.get("similarity_threshold", config.get("similarity_threshold")), None, high=1
        ),
    )


def create_chat_agent(agent, *, course_id: int, context: dict | None = None):
    config = agent_config_from_instance(agent, course_id=course_id)
    stored = agent.config if isinstance(agent.config, dict) else {}
    if stored.get("workflow_mode") == "langgraph":
        # Fail closed when a published graph is damaged; never silently run another pipeline.
        return WorkflowAgent(config, stored.get("workflow_dag"), context=context)
    if stored.get("workflow_mode") == "draft":
        raise ValueError("Agent workflow has not been published")
    return QAAgent(config)
