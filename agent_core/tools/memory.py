"""Memory tools: ``memory.remember`` and ``memory.recall``.

Both tools act strictly as the executing agent inside the executing session
(``ToolContext``): an agent can only write its own ``agent``- and
``session``-scoped records, never ``shared`` ones.  They are ordinary tools —
the agent must be granted them explicitly and every call passes the same
permission/approval gate as any other tool.
"""

from __future__ import annotations

from collections.abc import Mapping
from typing import Any

from ..clock import format_iso
from ..errors import AgentCoreError, PermissionDeniedError, ValidationError
from ..memory.permissions import MemoryActor
from ..memory.service import MemoryService
from .base import RiskLevel, ToolContext, ToolResult, ToolSpec


def _failure(exc: AgentCoreError) -> ToolResult:
    return ToolResult.failure(exc.code, exc.message, **exc.details)


class MemoryRememberTool:
    """Stores a record in the executing agent's memory."""

    spec = ToolSpec(
        name="memory.remember",
        description=(
            "Store a durable memory for yourself (optionally under a key so later "
            "writes with the same key update it). Scope 'agent' is visible in every "
            "session; scope 'session' only in the current one."
        ),
        input_schema={
            "type": "object",
            "properties": {
                "content": {"type": "string", "minLength": 1, "maxLength": 8000},
                "kind": {
                    "type": "string",
                    "enum": ["fact", "preference", "note", "summary", "episodic", "working"],
                },
                "key": {"type": "string", "minLength": 1, "maxLength": 128},
                "scope": {"type": "string", "enum": ["agent", "session"]},
                "tags": {
                    "type": "array",
                    "items": {"type": "string", "minLength": 1, "maxLength": 64},
                    "maxItems": 20,
                },
                "importance": {"type": "number", "minimum": 0, "maximum": 1},
                "confidence": {"type": "number", "minimum": 0, "maximum": 1},
                "data": {"type": "object", "maxProperties": 50},
                "ttl_seconds": {"type": "integer", "minimum": 1, "maximum": 31536000},
                "on_conflict": {
                    "type": "string",
                    "enum": ["supersede", "keep_existing", "merge"],
                },
            },
            "required": ["content"],
            "additionalProperties": False,
        },
        output_schema={
            "type": "object",
            "properties": {
                "memory_id": {"type": "string"},
                "created": {"type": "boolean"},
                "superseded_id": {"type": ["string", "null"]},
                "key": {"type": ["string", "null"]},
                "scope": {"type": "string"},
                "kind": {"type": "string"},
                "version": {"type": "integer"},
                "expires_at": {"type": ["string", "null"]},
            },
            "required": ["memory_id", "created", "scope", "kind", "version"],
            "additionalProperties": False,
        },
        # Writes durable state the agent can read back later: more than a
        # read-only tool, but not approval-gated.
        risk=RiskLevel.MEDIUM,
        tags=("memory", "safe"),
    )

    def __init__(self, memories: MemoryService | None = None) -> None:
        self._memories = memories

    def execute(self, arguments: Mapping[str, Any], context: ToolContext) -> ToolResult:
        if self._memories is None:
            return ToolResult.failure("memory_unavailable", "memory is not configured")
        scope = str(arguments.get("scope", "agent"))
        try:
            result = self._memories.remember(
                agent_id=context.agent_id,
                content=arguments["content"],
                actor=MemoryActor.agent(context.agent_id, session_id=context.session_id),
                kind=arguments.get("kind", "fact"),
                scope=scope,
                session_id=context.session_id if scope == "session" else None,
                key=arguments.get("key"),
                data=arguments.get("data"),
                tags=arguments.get("tags", ()),
                importance=arguments.get("importance", 0.5),
                confidence=arguments.get("confidence", 1.0),
                source="tool:memory.remember",
                ttl_seconds=arguments.get("ttl_seconds"),
                on_conflict=arguments.get("on_conflict", "supersede"),
                trace_id=context.trace_id,
            )
        except (ValidationError, PermissionDeniedError) as exc:
            return _failure(exc)
        except AgentCoreError as exc:
            return ToolResult.failure(exc.code, exc.message)
        record = result.record
        return ToolResult.success(
            {
                "memory_id": record.id,
                "created": result.created,
                "superseded_id": result.superseded_id,
                "key": record.key,
                "scope": record.scope.value,
                "kind": record.kind,
                "version": record.version,
                "expires_at": format_iso(record.expires_at),
            }
        )


class MemoryRecallTool:
    """Searches the executing agent's readable memory (own records + shared)."""

    spec = ToolSpec(
        name="memory.recall",
        description=(
            "Search your stored memory (your own records and shared records) and "
            "return the best matches for a query."
        ),
        input_schema={
            "type": "object",
            "properties": {
                "query": {"type": "string", "minLength": 1, "maxLength": 2000},
                "limit": {"type": "integer", "minimum": 1, "maximum": 20},
                "kind": {"type": "string", "minLength": 1, "maxLength": 64},
                "tags": {
                    "type": "array",
                    "items": {"type": "string", "minLength": 1, "maxLength": 64},
                    "maxItems": 20,
                },
                "scope": {"type": "string", "enum": ["agent", "session", "shared"]},
            },
            "required": ["query"],
            "additionalProperties": False,
        },
        output_schema={
            "type": "object",
            "properties": {
                "memories": {
                    "type": "array",
                    "maxItems": 20,
                    "items": {
                        "type": "object",
                        "properties": {
                            "id": {"type": "string"},
                            "scope": {"type": "string"},
                            "kind": {"type": "string"},
                            "key": {"type": ["string", "null"]},
                            "content": {"type": "string"},
                            "data": {"type": ["object", "null"]},
                            "tags": {"type": "array", "items": {"type": "string"}},
                            "importance": {"type": "number"},
                            "confidence": {"type": "number"},
                            "score": {"type": "number"},
                            "updated_at": {"type": "string"},
                        },
                        "required": [
                            "id",
                            "scope",
                            "kind",
                            "content",
                            "tags",
                            "importance",
                            "confidence",
                            "score",
                            "updated_at",
                        ],
                        "additionalProperties": False,
                    },
                },
                "count": {"type": "integer"},
            },
            "required": ["memories", "count"],
            "additionalProperties": False,
        },
        tags=("memory", "safe"),
    )

    def __init__(self, memories: MemoryService | None = None) -> None:
        self._memories = memories

    def execute(self, arguments: Mapping[str, Any], context: ToolContext) -> ToolResult:
        if self._memories is None:
            return ToolResult.failure("memory_unavailable", "memory is not configured")
        scope = arguments.get("scope")
        try:
            results = self._memories.search(
                actor=MemoryActor.agent(context.agent_id, session_id=context.session_id),
                query=arguments["query"],
                kinds=[arguments["kind"]] if arguments.get("kind") else None,
                tags=arguments.get("tags"),
                scopes=[scope] if scope else None,
                limit=arguments.get("limit", 5),
            )
        except (ValidationError, PermissionDeniedError) as exc:
            return _failure(exc)
        except AgentCoreError as exc:
            return ToolResult.failure(exc.code, exc.message)
        memories = [
            {
                "id": item.record.id,
                "scope": item.record.scope.value,
                "kind": item.record.kind,
                "key": item.record.key,
                "content": item.record.content,
                "data": item.record.data,
                "tags": list(item.record.tags),
                "importance": item.record.importance,
                "confidence": item.record.confidence,
                "score": round(item.score, 6),
                "updated_at": format_iso(item.record.updated_at),
            }
            for item in results
        ]
        return ToolResult.success({"memories": memories, "count": len(memories)})


__all__ = ["MemoryRecallTool", "MemoryRememberTool"]
