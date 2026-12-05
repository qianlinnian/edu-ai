"""Workflow schema, validation and publication snapshots (no database dependencies)."""

from copy import deepcopy
from typing import Any

SUPPORTED_WORKFLOW_NODE_TYPES = {
    "input_node": {
        "label": "User Input",
        "semantic": "Workflow entrypoint. Accepts the incoming learner request.",
        "runtime_supported": True,
    },
    "rag_node": {
        "label": "Knowledge Retrieval",
        "semantic": "Retrieves course context before the LLM step.",
        "runtime_supported": True,
    },
    "llm_node": {
        "label": "LLM",
        "semantic": "Generates the final answer for the current QA workflow.",
        "runtime_supported": True,
    },
    "output_node": {
        "label": "Output",
        "semantic": "Marks the final response returned to chat clients.",
        "runtime_supported": True,
    },
    "grading_node": {
        "label": "Grading",
        "semantic": "Grades the incoming text using the node's assignment and rubric.",
        "runtime_supported": True,
    },
    "analytics_node": {
        "label": "Analytics",
        "semantic": "Reads learning analytics for the authenticated user and course.",
        "runtime_supported": True,
    },
    "exercise_node": {
        "label": "Exercise",
        "semantic": "Generates exercises using the configured topic and difficulty.",
        "runtime_supported": True,
    },
    "condition_node": {
        "label": "Condition",
        "semantic": "Routes to the true or false edge using a declarative condition.",
        "runtime_supported": True,
    },
}
RUNTIME_WORKFLOW_NODE_TYPES = {
    name for name, meta in SUPPORTED_WORKFLOW_NODE_TYPES.items() if meta["runtime_supported"]
}

MODEL_PROVIDER_MAP = {
    "qwen-max": "dashscope",
    "qwen-vl-max": "dashscope",
    "text-embedding-v3": "dashscope",
    "glm-4": "zhipu",
    "deepseek-chat": "deepseek",
    "deepseek-reasoner": "deepseek",
}

MODEL_PROVIDER_PREFIX_MAP = {
    "qwen": "dashscope",
    "glm": "zhipu",
    "deepseek": "deepseek",
}


def infer_llm_provider_from_model(model: str | None) -> str:
    model_name = str(model or "").strip().lower()
    if model_name in MODEL_PROVIDER_MAP:
        return MODEL_PROVIDER_MAP[model_name]
    for prefix, provider in MODEL_PROVIDER_PREFIX_MAP.items():
        if model_name.startswith(prefix):
            return provider
    return "dashscope"


def validate_workflow_dag(workflow_dag: dict[str, Any] | None, *, course_id: int | None = None) -> dict:
    """Validate drafts, and separately report graph errors that prevent execution."""
    errors: list[str] = []
    publish_errors: list[str] = []
    result = {"errors": errors, "publish_errors": publish_errors, "warnings": [], "summary": {}}
    if not isinstance(workflow_dag, dict):
        errors.append("workflow_dag must be an object")
        return result
    nodes, edges = workflow_dag.get("nodes"), workflow_dag.get("edges")
    if not isinstance(nodes, list):
        errors.append("workflow_dag.nodes must be a list")
    if not isinstance(edges, list):
        errors.append("workflow_dag.edges must be a list")
    if errors:
        return result
    if len(nodes) > 64 or len(edges) > 128:
        errors.append("Workflow supports at most 64 nodes and 128 edges")
        return result
    by_id: dict[str, dict] = {}
    counts: dict[str, int] = {}
    for index, node in enumerate(nodes, 1):
        if not isinstance(node, dict) or not isinstance(node.get("id"), str) or not node["id"].strip():
            errors.append(f"Node #{index} requires a nonempty string id")
            continue
        node_id = node["id"]
        if node_id.strip() != node_id or node_id in {"__start__", "__end__"}:
            errors.append(f"Invalid node id: {node_id}")
        if node_id in by_id:
            errors.append(f"Duplicate node id: {node_id}")
            continue
        data = node.get("data")
        if (
            not isinstance(data, dict)
            or not isinstance(data.get("nodeType"), str)
            or data["nodeType"] not in SUPPORTED_WORKFLOW_NODE_TYPES
        ):
            errors.append(f"Node {node_id} has unsupported nodeType")
            continue
        by_id[node_id] = node
        kind = data["nodeType"]
        counts[kind] = counts.get(kind, 0) + 1
        for key in ("model", "systemPrompt", "description", "rubricText", "referenceAnswer", "topic", "value"):
            if key in data and (not isinstance(data[key], str) or len(data[key]) > 20000):
                errors.append(f"Node {node_id} requires {key} to be a string of at most 20000 characters")
        if "label" in data and (not isinstance(data["label"], str) or len(data["label"]) > 200):
            errors.append(f"Node {node_id} label must be a string of at most 200 characters")
        if kind == "rag_node":
            if type(data.get("topK")) is not int or not 1 <= data["topK"] <= 50:
                errors.append(f"RAG node {node_id} requires topK between 1 and 50")
            similarity = data.get("similarity")
            if type(similarity) not in (float, int) or not 0 <= similarity <= 1:
                errors.append(f"RAG node {node_id} requires similarity between 0 and 1")
            if course_id is not None and data.get("course", course_id) != course_id:
                errors.append(f"RAG node {node_id} course must match the workflow course")
        if kind == "llm_node" and not str(data.get("model") or "").strip():
            errors.append(f"LLM node {node_id} requires model")
        for key, low, high in (("temperature", 0, 2), ("maxTokens", 1, 16384)):
            if key in data:
                value = data[key]
                if type(value) not in (int, float) or not low <= value <= high:
                    errors.append(f"Node {node_id} requires {key} between {low} and {high}")
                elif key == "maxTokens" and type(value) is not int:
                    errors.append(f"Node {node_id} requires integer maxTokens")
        if kind == "condition_node":
            if data.get("condition", "has_context") not in ("contains", "has_context"):
                errors.append(f"Condition node {node_id} has unsupported condition")
            if data.get("condition") == "contains" and not str(data.get("value") or "").strip():
                errors.append(f"Condition node {node_id} requires a keyword value")
        if kind == "grading_node":
            if not str(data.get("description") or "").strip():
                errors.append(f"Grading node {node_id} requires an assignment description")
            value = data.get("maxScore", 100)
            if type(value) not in (float, int) or not 0 < value <= 10000:
                errors.append(f"Grading node {node_id} requires maxScore between 0 and 10000")
        if kind == "exercise_node":
            for key, default, low, high in (("count", 5, 1, 10), ("difficulty", 2, 1, 5)):
                value = data.get(key, default)
                if type(value) is not int or not low <= value <= high:
                    errors.append(f"Exercise node {node_id} requires {key} between {low} and {high}")
    for kind in ("input_node", "output_node"):
        if counts.get(kind, 0) == 0:
            errors.append(f"Workflow requires {kind}")
        elif counts[kind] > 1:
            errors.append(f"Workflow supports only one {kind}")
    adjacency = {node_id: [] for node_id in by_id}
    incoming = {node_id: 0 for node_id in by_id}
    outgoing_edges: dict[str, list[dict]] = {node_id: [] for node_id in by_id}
    seen_edges: set[tuple] = set()
    for index, edge in enumerate(edges, 1):
        if not isinstance(edge, dict):
            errors.append(f"Edge #{index} must be an object")
            continue
        source, target = edge.get("source"), edge.get("target")
        if not isinstance(source, str) or not isinstance(target, str) or source not in by_id or target not in by_id:
            errors.append(f"Edge #{index} references unknown nodes")
            continue
        if source == target:
            errors.append(f"Edge #{index} cannot connect a node to itself")
            continue
        handle = edge.get("sourceHandle")
        if handle is not None and not isinstance(handle, str):
            errors.append(f"Edge #{index} sourceHandle must be a string")
            continue
        identity = (source, target, handle)
        if identity in seen_edges:
            errors.append(f"Duplicate edge: {source} -> {target}")
        seen_edges.add(identity)
        adjacency[source].append(target)
        incoming[target] += 1
        outgoing_edges[source].append(edge)
    if errors:
        return result
    entry = next(i for i, n in by_id.items() if n["data"]["nodeType"] == "input_node")
    output = next(i for i, n in by_id.items() if n["data"]["nodeType"] == "output_node")
    for node_id, node in by_id.items():
        kind = node["data"]["nodeType"]
        outgoing = outgoing_edges[node_id]
        if kind == "input_node" and incoming[node_id]:
            publish_errors.append("Input node must be a start node")
        if kind == "output_node":
            if outgoing:
                publish_errors.append("Output node must be an end node")
        elif kind == "condition_node":
            if len(outgoing) != 2 or {e.get("sourceHandle") for e in outgoing} != {"true", "false"}:
                publish_errors.append(f"Condition node {node_id} requires true and false outgoing handles")
        elif len(outgoing) != 1:
            publish_errors.append(f"Node {node_id} requires one outgoing edge; use condition_node for branching")

    def reachable(source: str) -> set[str]:
        seen: set[str] = set()
        stack = [source]
        while stack:
            current = stack.pop()
            if current not in seen:
                seen.add(current)
                stack.extend(adjacency[current])
        return seen

    reached = reachable(entry)
    for node_id in by_id:
        if node_id not in reached:
            publish_errors.append(f"Node {node_id} is unreachable from input_node")
        if output not in reachable(node_id):
            publish_errors.append(f"Node {node_id} cannot reach output_node")
    degrees = dict(incoming)
    queue = [i for i, degree in degrees.items() if degree == 0]
    order: list[str] = []
    while queue:
        current = queue.pop(0)
        order.append(current)
        for target in adjacency[current]:
            degrees[target] -= 1
            if degrees[target] == 0:
                queue.append(target)
    if len(order) != len(by_id):
        publish_errors.append("Workflow must be acyclic")
    result["summary"] = {
        "node_count": len(nodes),
        "edge_count": len(edges),
        "node_type_counts": counts,
        "start_node_ids": [entry],
        "end_node_ids": [output],
        "execution_order": order,
        "ui_only_node_ids": [],
        "runtime_supported_node_types": sorted(RUNTIME_WORKFLOW_NODE_TYPES),
    }
    return result


def build_agent_runtime_config_from_workflow(workflow_dag: dict[str, Any], *, course_id: int) -> dict:
    validation = validate_workflow_dag(workflow_dag, course_id=course_id)
    errors = validation["errors"] + validation["publish_errors"]
    if errors:
        raise ValueError("; ".join(errors))
    nodes = workflow_dag["nodes"]

    def first(kind):
        return next((n for n in nodes if n["data"]["nodeType"] == kind), None)

    rag, llm = first("rag_node"), first("llm_node")
    model = llm["data"]["model"] if llm else "qwen-max"
    return {
        "agent_type": "workflow",
        "workflow_mode": "langgraph",
        "runtime_note": "Canvas nodes and edges execute as a compiled LangGraph StateGraph.",
        "course_id": course_id,
        "workflow_dag": deepcopy(workflow_dag),
        "top_k": rag["data"]["topK"] if rag else 5,
        "similarity_threshold": rag["data"]["similarity"] if rag else None,
        "llm_model": model,
        "llm_provider": infer_llm_provider_from_model(model),
        "tools": ["rag"] if rag else [],
        "workflow_summary": validation["summary"],
        "workflow_mapping": {
            f"{kind}_id": first(kind)["id"] if first(kind) else None
            for kind in ("input_node", "rag_node", "llm_node", "output_node")
        },
    }
