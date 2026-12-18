"""Strict, bounded JSON helpers for knowledge documents and metadata.

The rest of Agent Core deliberately uses a small JSON subset.  Knowledge
ingestion needs the same guarantees: no NaN/infinity, no duplicate object keys
when parsing, no unbounded nesting, and no non-string object keys.
"""

from __future__ import annotations

import json
import math
from typing import Any

MAX_JSON_DEPTH = 32
MAX_JSON_BYTES = 2_000_000


class JsonContractError(ValueError):
    """A value cannot be represented by the strict knowledge JSON contract."""


def _check(value: Any, *, depth: int = 0, budget: list[int]) -> None:
    if depth > MAX_JSON_DEPTH:
        raise JsonContractError("JSON value is too deeply nested")
    budget[0] += 1
    if budget[0] > 1_000_000:
        raise JsonContractError("JSON value has too many nodes")
    if value is None or isinstance(value, bool | str):
        if isinstance(value, str):
            budget[1] += len(value)
            if len(value) > 1_000_000 or budget[1] > MAX_JSON_BYTES:
                raise JsonContractError("JSON string is too large")
        return
    if isinstance(value, int):
        if value.bit_length() > 4096:
            raise JsonContractError("JSON integer is too large")
        return
    if isinstance(value, float):
        if not math.isfinite(value):
            raise JsonContractError("JSON numbers must be finite")
        return
    if isinstance(value, list):
        for child in value:
            _check(child, depth=depth + 1, budget=budget)
        return
    if isinstance(value, dict):
        if not all(isinstance(key, str) for key in value):
            raise JsonContractError("JSON object keys must be strings")
        for key, child in value.items():
            budget[1] += len(key)
            if len(key) > 1_000_000 or budget[1] > MAX_JSON_BYTES:
                raise JsonContractError("JSON object is too large")
            _check(child, depth=depth + 1, budget=budget)
        return
    raise JsonContractError(f"unsupported JSON value type: {type(value).__name__}")


def json_bytes(value: Any) -> bytes:
    """Return canonical ASCII JSON or raise :class:`JsonContractError`."""
    _check(value, budget=[0, 0])
    try:
        encoded = json.dumps(
            value,
            sort_keys=True,
            ensure_ascii=True,
            allow_nan=False,
            separators=(",", ":"),
        ).encode("ascii")
    except (TypeError, ValueError, OverflowError, RecursionError) as exc:
        raise JsonContractError("value is not strict JSON") from exc
    if len(encoded) > MAX_JSON_BYTES:
        raise JsonContractError("JSON value is too large")
    return encoded


def dump_json(value: Any) -> str:
    return json_bytes(value).decode("ascii")


def unique_object(pairs: list[tuple[str, Any]]) -> dict[str, Any]:
    """``object_pairs_hook`` that rejects duplicate keys instead of hiding them."""
    result: dict[str, Any] = {}
    for key, value in pairs:
        if key in result:
            raise ValueError("duplicate JSON object key")
        result[key] = value
    return result


def reject_constant(_: str) -> Any:
    raise ValueError("non-finite JSON number")


def loads_strict(text: str) -> Any:
    """Parse JSON with duplicate-key and non-finite-number rejection."""
    try:
        value = json.loads(
            text,
            object_pairs_hook=unique_object,
            parse_constant=reject_constant,
        )
        json_bytes(value)
        return value
    except (ValueError, TypeError, RecursionError) as exc:
        raise JsonContractError("malformed or unsafe JSON") from exc
