from __future__ import annotations

import json
import re
from math import isfinite
from typing import Any


def _reject_json_constant(value: str):
    raise ValueError("Non-finite numbers are not valid JSON")


def _finite_json_float(value: str) -> float:
    numeric = float(value)
    if not isfinite(numeric):
        raise ValueError("JSON number is outside the finite numeric range")
    return numeric


def extract_json_value(raw_text: str) -> Any:
    text = raw_text.strip()
    fenced = re.search(r"```(?:json)?\s*([\s\S]*?)\s*```", text, flags=re.IGNORECASE)
    if fenced:
        text = fenced.group(1).strip()

    try:
        return json.loads(text, parse_constant=_reject_json_constant, parse_float=_finite_json_float)
    except json.JSONDecodeError:
        start_candidates = [idx for idx in (text.find("["), text.find("{")) if idx >= 0]
        if not start_candidates:
            raise
        start = min(start_candidates)
        end = max(text.rfind("]"), text.rfind("}"))
        if end <= start:
            raise
        return json.loads(text[start : end + 1], parse_constant=_reject_json_constant, parse_float=_finite_json_float)


def extract_json_object(raw_text: str, *, error_message: str = "Expected a JSON object") -> dict[str, Any]:
    data = extract_json_value(raw_text)
    if not isinstance(data, dict):
        raise ValueError(error_message)
    return data


def extract_json_object_list(
    raw_text: str,
    *,
    list_key: str | None = None,
    error_message: str = "Expected a JSON array",
) -> list[dict[str, Any]]:
    data = extract_json_value(raw_text)
    if isinstance(data, list):
        return [item for item in data if isinstance(item, dict)]
    if isinstance(data, dict) and list_key and isinstance(data.get(list_key), list):
        return [item for item in data[list_key] if isinstance(item, dict)]
    raise ValueError(error_message)


def normalize_string_list(value: Any) -> list[str]:
    if value is None:
        return []
    if isinstance(value, list):
        return [str(item).strip() for item in value if str(item).strip()]
    text = str(value).strip()
    return [text] if text else []


def normalize_bounded_score(value: Any, maximum: float, *, strict: bool = False) -> float:
    limit = float(maximum)
    if not isfinite(limit) or limit <= 0:
        raise ValueError("Score maximum must be positive and finite")
    try:
        if strict and isinstance(value, bool):
            raise ValueError("Boolean values are not scores")
        if isinstance(value, str):
            pattern = r"\s*([+-]?(?:\d+(?:\.\d*)?|\.\d+)(?:[eE][+-]?\d+)?)\s*(?:分)?\s*"
            match = re.fullmatch(pattern, value) if strict else re.search(r"-?\d+(?:\.\d+)?", value)
            if strict and match is None:
                raise ValueError("Grading output requires a numeric score")
            numeric = float(match.group(1) if strict else match.group(0)) if match else 0.0
        else:
            numeric = float(value)
    except (TypeError, ValueError, OverflowError):
        if strict:
            raise ValueError("Grading output requires a finite numeric score") from None
        numeric = 0.0
    if not isfinite(numeric):
        if strict:
            raise ValueError("Grading output requires a finite numeric score")
        numeric = 0.0
    if strict and not 0 <= numeric <= limit:
        raise ValueError("Grading score must be within the assignment's point range")
    return round(min(max(numeric, 0.0), limit), 2)
