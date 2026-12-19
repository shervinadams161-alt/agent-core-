"""Repository interfaces (Protocols) and their SQLite implementations.

Services depend only on the Protocols, so the storage engine is replaceable
and tests can use either the real SQLite implementation (on a temp file) or a
fake.
"""

from __future__ import annotations

import json
import sqlite3
from collections.abc import Collection
from contextlib import AbstractContextManager
from typing import Any, Protocol

from ..clock import format_iso, parse_iso
from ..errors import ConflictError
from ..models import (
    TERMINAL_PROPOSAL_STATUSES,
    Agent,
    AgentStatus,
    Approval,
    ApprovalStatus,
    EventRecord,
    Message,
    ModelInvocation,
    ProposalStatus,
    Session,
    SessionStatus,
    StepStatus,
    Task,
    TaskAttempt,
    TaskPriority,
    TaskStatus,
    TaskStep,
    TaskTransition,
    ToolExecution,
    ToolProposal,
)
from .database import SqliteDatabase

TaskTransitionList = list[TaskTransition]
TaskList = list[Task]
TaskAttemptList = list[TaskAttempt]
TaskStepList = list[TaskStep]
MessageList = list[Message]
ToolProposalList = list[ToolProposal]
ModelInvocationList = list[ModelInvocation]


def timestamp_order_sql(column: str) -> str:
    """SQL expression that sorts stored ISO-8601 ``…Z`` timestamps chronologically.

    ``format_iso`` omits the fractional part when the microseconds are zero, and
    ``"...:00.5Z"`` sorts before ``"...:00Z"`` as text, so a plain
    ``ORDER BY created_at`` can place a later row first.  Padding the missing
    fraction makes the text order equal the time order, which is what pagination
    needs to stay stable.
    """
    return (
        f"CASE WHEN instr({column}, '.') = 0 THEN replace({column}, 'Z', '.000000Z') "
        f"ELSE {column} END"
    )


# --- Repository interfaces ---------------------------------------------------


class Repository(Protocol):
    def close(self) -> None: ...


class AgentRepository(Protocol):
    def add(self, agent: Agent) -> None: ...

    def get(self, agent_id: str) -> Agent | None: ...

    def get_by_name(self, name: str) -> Agent | None: ...

    def update(self, agent: Agent) -> None: ...

    def update_config(self, agent: Agent) -> None:
        """Update every column except ``status`` / ``status_reason``.

        Permission and model-config changes must never write back the status
        they read: status is owned by the compare-and-set :meth:`update_status`,
        so a concurrent lifecycle change cannot be clobbered by a config write.
        """
        ...

    def update_status(self, agent: Agent, *, expected_status: AgentStatus) -> bool:
        """Compare-and-set status write; True only when the stored status matched."""
        ...

    def list(self, *, limit: int | None = None, offset: int = 0) -> list[Agent]: ...


class SessionRepository(Protocol):
    def add(self, session: Session) -> None: ...

    def get(self, session_id: str) -> Session | None: ...

    def update(self, session: Session) -> None: ...

    def list(
        self,
        *,
        agent_id: str | None = None,
        limit: int | None = None,
        offset: int = 0,
    ) -> list[Session]: ...

    def status_counts(self, agent_id: str) -> dict[str, int]:
        """``status -> number of sessions`` for one agent (missing statuses absent)."""
        ...

    def latest_updated_at(self, agent_id: str) -> str | None:
        """Stored ``updated_at`` of the agent's most recently updated session."""
        ...


class TaskRepository(Protocol):
    def add(self, task: Task) -> None: ...

    def get(self, task_id: str) -> Task | None: ...

    def transition(self, task: Task, *, expected_status: TaskStatus) -> bool:
        """Apply a lifecycle transition only if the stored status is ``expected_status``.

        Returns True when the row was updated; False when another actor changed
        the status concurrently (the caller reports a structured conflict).
        """
        ...

    def increment_tool_calls(self, task_id: str, *, delta: int, now: str) -> int:
        """Atomically add ``delta`` to ``tool_calls`` without touching status."""
        ...

    def list(
        self,
        *,
        agent_id: str | None = None,
        session_id: str | None = None,
        status: TaskStatus | None = None,
        limit: int | None = None,
        offset: int = 0,
    ) -> list[Task]: ...

    def list_queued(self, *, limit: int) -> TaskList:
        """Queued tasks in dispatch order: priority, then schedule, then age."""
        ...

    def count_running(self, agent_id: str) -> int:
        """Tasks of ``agent_id`` currently in ``running``."""
        ...

    def running_counts(self) -> dict[str, int]:
        """``agent_id -> number of running tasks`` for every agent with one."""
        ...

    def status_counts(self, agent_id: str | None = None) -> dict[str, int]:
        """``status -> number of tasks``, for one agent or for all (missing statuses absent)."""
        ...

    def count_queued(self) -> int:
        """Number of tasks in ``queued``."""
        ...

    def latest_updated_at(self, agent_id: str) -> str | None:
        """Stored ``updated_at`` of the agent's most recently updated task."""
        ...

    def begin_attempt(self, task_id: str, *, now: str) -> int:
        """Atomically increment the attempt counter and return the new value."""
        ...

    def add_transition(self, transition: TaskTransition) -> TaskTransition: ...

    def list_transitions(self, task_id: str) -> TaskTransitionList: ...

    def claim(
        self,
        task_id: str,
        *,
        started_at: str,
        now: str,
        max_running_per_agent: int | None = None,
    ) -> bool:
        """Atomically move a task ``queued -> running``; True when this call won.

        With ``max_running_per_agent`` the claim is refused while the task's
        agent already runs that many tasks.  The guard is part of the same
        conditional UPDATE, so two executors can never both pass it.
        """
        ...

    def reclaim_for_resume(
        self, task_id: str, *, now: str, max_running_per_agent: int | None = None
    ) -> bool:
        """Atomically move a task ``waiting_approval -> running``; True when won."""
        ...


class TaskAttemptRepository(Protocol):
    def add(self, attempt: TaskAttempt) -> TaskAttempt: ...

    def finish(
        self,
        task_id: str,
        attempt: int,
        *,
        status: str,
        ended_at: str,
        reason: str | None = None,
        error: dict[str, Any] | None = None,
        result: dict[str, Any] | None = None,
    ) -> bool: ...

    def list(self, task_id: str) -> TaskAttemptList: ...

    def latest(self, task_id: str) -> TaskAttempt | None: ...


class TaskStepRepository(Protocol):
    def add_many(self, steps: list[TaskStep]) -> None: ...

    def list(self, task_id: str) -> TaskStepList: ...

    def get(self, task_id: str, position: int) -> TaskStep | None: ...

    def update(self, step: TaskStep, *, expected_status: StepStatus) -> bool:
        """Compare-and-set step write; True only when the stored status matched."""
        ...


class ApprovalRepository(Protocol):
    def add(self, approval: Approval) -> None: ...

    def get(self, approval_id: str) -> Approval | None: ...

    def transition_status(
        self,
        approval_id: str,
        *,
        from_status: ApprovalStatus,
        to_status: ApprovalStatus,
        decided_at: str | None = None,
        decided_by: str | None = None,
        decision_reason: str | None = None,
        consumption_token: str | None = None,
    ) -> bool:
        """Atomically move an approval from ``from_status`` to ``to_status``.

        Returns True only when the row was still in ``from_status``.  There is
        no unconditional update: terminal approvals (rejected, cancelled,
        expired, consumed) can never be rewritten, and of two concurrent
        decisions exactly one wins.
        """
        ...

    def list(
        self,
        *,
        task_id: str | None = None,
        agent_id: str | None = None,
        status: ApprovalStatus | None = None,
        limit: int | None = None,
        offset: int = 0,
    ) -> list[Approval]: ...


class ToolExecutionRepository(Protocol):
    def add(self, execution: ToolExecution) -> None: ...

    def list(
        self, *, task_id: str | None = None, agent_id: str | None = None
    ) -> list[ToolExecution]: ...


class EventRepository(Protocol):
    def add(self, event: EventRecord) -> EventRecord: ...

    def list(
        self,
        *,
        aggregate_id: str | None = None,
        aggregate_type: str | None = None,
        event_type: str | None = None,
        event_types: Collection[str] | None = None,
        after_id: int | None = None,
        limit: int = 1000,
        offset: int = 0,
    ) -> list[EventRecord]:
        """Events in insertion order (``id`` ascending).

        ``after_id`` is an exclusive cursor (``id > after_id``); ``event_types``
        restricts the result to a set of type names.  An empty ``event_types``
        collection matches nothing.
        """
        ...


class MessageRepository(Protocol):
    def add(self, message: Message) -> Message: ...

    def get_by_dedupe(self, *, session_id: str, dedupe_key: str) -> Message | None: ...

    def list(self, *, session_id: str, limit: int = 500, offset: int = 0) -> MessageList:
        """The newest ``limit`` messages (after skipping ``offset``), oldest first."""
        ...

    def count(self, *, session_id: str) -> int: ...


class ModelInvocationRepository(Protocol):
    def add(self, invocation: ModelInvocation) -> None: ...

    def get(self, invocation_id: str) -> ModelInvocation | None: ...

    def list(
        self, *, task_id: str | None = None, session_id: str | None = None
    ) -> ModelInvocationList: ...


class ToolProposalRepository(Protocol):
    def add(self, proposal: ToolProposal) -> None: ...

    def get(self, proposal_id: str) -> ToolProposal | None: ...

    def list(self, *, task_id: str | None = None) -> ToolProposalList: ...

    def transition_status(
        self,
        proposal_id: str,
        *,
        from_status: ProposalStatus,
        to_status: ProposalStatus,
        approval_id: str | None = None,
        execution_id: str | None = None,
        updated_at: str,
    ) -> bool: ...


# --- Row helpers --------------------------------------------------------------


def _json(value: str | None) -> Any:
    return None if value is None else json.loads(value)


def _row_to_agent(row: sqlite3.Row) -> Agent:
    return Agent(
        id=row["id"],
        name=row["name"],
        description=row["description"],
        version=row["version"],
        status=AgentStatus(row["status"]),
        status_reason=row["status_reason"],
        capabilities=tuple(json.loads(row["capabilities"])),
        allowed_tools=frozenset(json.loads(row["allowed_tools"])),
        max_tool_calls_per_task=int(row["max_tool_calls_per_task"]),
        metadata=json.loads(row["metadata"]),
        created_at=parse_iso(row["created_at"]),
        updated_at=parse_iso(row["updated_at"]),
        system_prompt=row["system_prompt"] or "",
        preferred_provider=row["preferred_provider"],
        preferred_model=row["preferred_model"],
    )


def _row_to_session(row: sqlite3.Row) -> Session:
    return Session(
        id=row["id"],
        agent_id=row["agent_id"],
        status=SessionStatus(row["status"]),
        status_reason=row["status_reason"],
        title=row["title"],
        metadata=json.loads(row["metadata"]),
        created_at=parse_iso(row["created_at"]),
        updated_at=parse_iso(row["updated_at"]),
        ended_at=parse_iso(row["ended_at"]) if row["ended_at"] else None,
        expires_at=parse_iso(row["expires_at"]) if row["expires_at"] else None,
        last_activity_at=(parse_iso(row["last_activity_at"]) if row["last_activity_at"] else None),
    )


def _row_to_task(row: sqlite3.Row) -> Task:
    return Task(
        id=row["id"],
        agent_id=row["agent_id"],
        session_id=row["session_id"],
        title=row["title"],
        input=json.loads(row["input"]),
        status=TaskStatus(row["status"]),
        status_reason=row["status_reason"],
        result=_json(row["result"]),
        error=_json(row["error"]),
        tool_calls=int(row["tool_calls"]),
        metadata=json.loads(row["metadata"]),
        created_at=parse_iso(row["created_at"]),
        updated_at=parse_iso(row["updated_at"]),
        started_at=parse_iso(row["started_at"]) if row["started_at"] else None,
        ended_at=parse_iso(row["ended_at"]) if row["ended_at"] else None,
        priority=TaskPriority(row["priority"]),
        depends_on=tuple(json.loads(row["depends_on"])),
        timeout_seconds=float(row["timeout_seconds"]) if row["timeout_seconds"] else None,
        max_attempts=int(row["max_attempts"]),
        attempt=int(row["attempt"]),
        next_attempt_at=parse_iso(row["next_attempt_at"]) if row["next_attempt_at"] else None,
        not_before=parse_iso(row["not_before"]) if row["not_before"] else None,
    )


def _row_to_attempt(row: sqlite3.Row) -> TaskAttempt:
    return TaskAttempt(
        id=int(row["id"]),
        task_id=row["task_id"],
        attempt=int(row["attempt"]),
        status=row["status"],
        reason=row["reason"],
        error=_json(row["error"]),
        result=_json(row["result"]),
        started_at=parse_iso(row["started_at"]),
        ended_at=parse_iso(row["ended_at"]) if row["ended_at"] else None,
    )


def _row_to_step(row: sqlite3.Row) -> TaskStep:
    return TaskStep(
        id=row["id"],
        task_id=row["task_id"],
        position=int(row["position"]),
        step_id=row["step_id"],
        tool=row["tool"],
        arguments=json.loads(row["arguments"]),
        depends_on=tuple(json.loads(row["depends_on"])),
        status=StepStatus(row["status"]),
        attempt=int(row["attempt"]),
        approval_id=row["approval_id"],
        execution_id=row["execution_id"],
        output=_json(row["output"]),
        error=_json(row["error"]),
        started_at=parse_iso(row["started_at"]) if row["started_at"] else None,
        ended_at=parse_iso(row["ended_at"]) if row["ended_at"] else None,
        updated_at=parse_iso(row["updated_at"]),
    )


def _row_to_transition(row: sqlite3.Row) -> TaskTransition:
    return TaskTransition(
        id=int(row["id"]),
        task_id=row["task_id"],
        from_status=TaskStatus(row["from_status"]) if row["from_status"] else None,
        to_status=TaskStatus(row["to_status"]),
        reason=row["reason"],
        actor=row["actor"],
        trace_id=row["trace_id"],
        occurred_at=parse_iso(row["occurred_at"]),
    )


def _row_to_approval(row: sqlite3.Row) -> Approval:
    return Approval(
        id=row["id"],
        agent_id=row["agent_id"],
        task_id=row["task_id"],
        session_id=row["session_id"],
        tool_name=row["tool_name"],
        arguments=json.loads(row["arguments"]),
        status=ApprovalStatus(row["status"]),
        reason=row["reason"],
        requested_at=parse_iso(row["requested_at"]),
        expires_at=parse_iso(row["expires_at"]),
        decided_at=parse_iso(row["decided_at"]) if row["decided_at"] else None,
        decided_by=row["decided_by"],
        decision_reason=row["decision_reason"],
        risk=row["risk"],
        binding=json.loads(row["binding_json"]) if row["binding_json"] else None,
        consumption_token=row["consumption_token"],
    )


def _row_to_tool_execution(row: sqlite3.Row) -> ToolExecution:
    return ToolExecution(
        id=row["id"],
        task_id=row["task_id"],
        agent_id=row["agent_id"],
        tool_name=row["tool_name"],
        arguments=json.loads(row["arguments"]),
        ok=bool(row["ok"]),
        output=_json(row["output"]),
        error=_json(row["error"]),
        duration_ms=float(row["duration_ms"]),
        approval_id=row["approval_id"],
        trace_id=row["trace_id"],
        created_at=parse_iso(row["created_at"]),
    )


def _row_to_event(row: sqlite3.Row) -> EventRecord:
    return EventRecord(
        id=int(row["id"]),
        event_type=row["event_type"],
        aggregate_type=row["aggregate_type"],
        aggregate_id=row["aggregate_id"],
        payload=json.loads(row["payload"]),
        trace_id=row["trace_id"],
        occurred_at=parse_iso(row["occurred_at"]),
    )


def _row_to_message(row: sqlite3.Row) -> Message:
    return Message(
        id=row["id"],
        session_id=row["session_id"],
        task_id=row["task_id"],
        role=row["role"],
        content=row["content"],
        tool_calls=json.loads(row["tool_calls"]),
        metadata=json.loads(row["metadata"]),
        created_at=parse_iso(row["created_at"]),
        dedupe_key=row["dedupe_key"],
    )


def _row_to_model_invocation(row: sqlite3.Row) -> ModelInvocation:
    return ModelInvocation(
        id=row["id"],
        request_id=row["request_id"],
        task_id=row["task_id"],
        session_id=row["session_id"],
        agent_id=row["agent_id"],
        provider=row["provider"],
        model=row["model"],
        status=row["status"],
        request_status=row["request_status"],
        response_status=row["response_status"],
        finish_reason=row["finish_reason"],
        provider_request_id=row["provider_request_id"],
        usage=_json(row["usage"]),
        latency_ms=float(row["latency_ms"]),
        attempts=int(row["attempts"]),
        retry_count=int(row["retry_count"]),
        error_code=row["error_code"],
        error_classification=row["error_classification"],
        error_message=row["error_message"],
        routing=json.loads(row["routing"]),
        streamed=bool(row["streamed"]),
        created_at=parse_iso(row["created_at"]),
    )


def _row_to_tool_proposal(row: sqlite3.Row) -> ToolProposal:
    return ToolProposal(
        id=row["id"],
        task_id=row["task_id"],
        session_id=row["session_id"],
        agent_id=row["agent_id"],
        model_invocation_id=row["model_invocation_id"],
        position=int(row["position"]),
        tool_name=row["tool_name"],
        arguments=json.loads(row["arguments"]),
        status=ProposalStatus(row["status"]),
        approval_id=row["approval_id"],
        execution_id=row["execution_id"],
        created_at=parse_iso(row["created_at"]),
        updated_at=parse_iso(row["updated_at"]),
    )


# --- SQLite implementations ---------------------------------------------------


class SqliteAgentRepository:
    def __init__(self, db: SqliteDatabase) -> None:
        self._db = db

    def add(self, agent: Agent) -> None:
        try:
            self._db.execute(
                """
                INSERT INTO agents (id, name, description, version, status, status_reason,
                                    capabilities, allowed_tools, max_tool_calls_per_task,
                                    metadata, created_at, updated_at, system_prompt,
                                    preferred_provider, preferred_model)
                VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
                """,
                (
                    agent.id,
                    agent.name,
                    agent.description,
                    agent.version,
                    agent.status.value,
                    agent.status_reason,
                    json.dumps(list(agent.capabilities)),
                    json.dumps(sorted(agent.allowed_tools)),
                    agent.max_tool_calls_per_task,
                    json.dumps(agent.metadata),
                    format_iso(agent.created_at),
                    format_iso(agent.updated_at),
                    agent.system_prompt,
                    agent.preferred_provider,
                    agent.preferred_model,
                ),
            )
        except sqlite3.IntegrityError as exc:
            raise ConflictError(
                f"agent already exists: name={agent.name!r} or id={agent.id!r}"
            ) from exc

    def get(self, agent_id: str) -> Agent | None:
        row = self._db.query_one("SELECT * FROM agents WHERE id = ?", (agent_id,))
        return _row_to_agent(row) if row else None

    def get_by_name(self, name: str) -> Agent | None:
        row = self._db.query_one("SELECT * FROM agents WHERE name = ?", (name,))
        return _row_to_agent(row) if row else None

    def update(self, agent: Agent) -> None:
        cursor = self._db.execute(
            """
            UPDATE agents SET name = ?, description = ?, version = ?, status = ?,
                   status_reason = ?, capabilities = ?, allowed_tools = ?,
                   max_tool_calls_per_task = ?, metadata = ?, updated_at = ?,
                   system_prompt = ?, preferred_provider = ?, preferred_model = ?
            WHERE id = ?
            """,
            (
                agent.name,
                agent.description,
                agent.version,
                agent.status.value,
                agent.status_reason,
                json.dumps(list(agent.capabilities)),
                json.dumps(sorted(agent.allowed_tools)),
                agent.max_tool_calls_per_task,
                json.dumps(agent.metadata),
                format_iso(agent.updated_at),
                agent.system_prompt,
                agent.preferred_provider,
                agent.preferred_model,
                agent.id,
            ),
        )
        if cursor.rowcount == 0:
            raise ConflictError(f"agent not found for update: {agent.id}")

    def update_config(self, agent: Agent) -> None:
        """Write the configuration columns only — never ``status`` / ``status_reason``."""
        cursor = self._db.execute(
            """
            UPDATE agents SET name = ?, description = ?, version = ?, capabilities = ?,
                   allowed_tools = ?, max_tool_calls_per_task = ?, metadata = ?, updated_at = ?,
                   system_prompt = ?, preferred_provider = ?, preferred_model = ?
            WHERE id = ?
            """,
            (
                agent.name,
                agent.description,
                agent.version,
                json.dumps(list(agent.capabilities)),
                json.dumps(sorted(agent.allowed_tools)),
                agent.max_tool_calls_per_task,
                json.dumps(agent.metadata),
                format_iso(agent.updated_at),
                agent.system_prompt,
                agent.preferred_provider,
                agent.preferred_model,
                agent.id,
            ),
        )
        if cursor.rowcount == 0:
            raise ConflictError(f"agent not found for update: {agent.id}")

    def update_status(self, agent: Agent, *, expected_status: AgentStatus) -> bool:
        """Compare-and-set status write.

        Agent status is read-modify-written by several actors (operator
        transitions and the runtime releasing ``busy``), so the write is
        conditional on the status the caller validated against.
        """
        cursor = self._db.execute(
            """
            UPDATE agents SET status = ?, status_reason = ?, updated_at = ?
            WHERE id = ? AND status = ?
            """,
            (
                agent.status.value,
                agent.status_reason,
                format_iso(agent.updated_at),
                agent.id,
                expected_status.value,
            ),
        )
        return cursor.rowcount == 1

    def list(self, *, limit: int | None = None, offset: int = 0) -> list[Agent]:
        order = timestamp_order_sql("created_at")
        sql = f"SELECT * FROM agents ORDER BY {order}, id"
        params: list[Any] = []
        if limit is not None:
            sql += " LIMIT ?"
            params.append(int(limit))
            if offset:
                sql += " OFFSET ?"
                params.append(int(offset))
        return [_row_to_agent(r) for r in self._db.query_all(sql, tuple(params))]


class SqliteSessionRepository:
    def __init__(self, db: SqliteDatabase) -> None:
        self._db = db

    def add(self, session: Session) -> None:
        try:
            self._db.execute(
                """
                INSERT INTO sessions (id, agent_id, status, status_reason, title, metadata,
                                      created_at, updated_at, ended_at, expires_at,
                                      last_activity_at)
                VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
                """,
                (
                    session.id,
                    session.agent_id,
                    session.status.value,
                    session.status_reason,
                    session.title,
                    json.dumps(session.metadata),
                    format_iso(session.created_at),
                    format_iso(session.updated_at),
                    format_iso(session.ended_at),
                    format_iso(session.expires_at),
                    format_iso(session.last_activity_at),
                ),
            )
        except sqlite3.IntegrityError as exc:
            raise ConflictError(f"session already exists or invalid agent: {session.id}") from exc

    def get(self, session_id: str) -> Session | None:
        row = self._db.query_one("SELECT * FROM sessions WHERE id = ?", (session_id,))
        return _row_to_session(row) if row else None

    def update(self, session: Session) -> None:
        cursor = self._db.execute(
            """
            UPDATE sessions SET status = ?, status_reason = ?, title = ?, metadata = ?,
                   updated_at = ?, ended_at = ?, expires_at = ?, last_activity_at = ?
            WHERE id = ?
            """,
            (
                session.status.value,
                session.status_reason,
                session.title,
                json.dumps(session.metadata),
                format_iso(session.updated_at),
                format_iso(session.ended_at),
                format_iso(session.expires_at),
                format_iso(session.last_activity_at),
                session.id,
            ),
        )
        if cursor.rowcount == 0:
            raise ConflictError(f"session not found for update: {session.id}")

    def list(
        self,
        *,
        agent_id: str | None = None,
        limit: int | None = None,
        offset: int = 0,
    ) -> list[Session]:
        order = timestamp_order_sql("created_at")
        sql = "SELECT * FROM sessions"
        params: list[Any] = []
        if agent_id is not None:
            sql += " WHERE agent_id = ?"
            params.append(agent_id)
        sql += f" ORDER BY {order}, id"
        if limit is not None:
            sql += " LIMIT ?"
            params.append(int(limit))
            if offset:
                sql += " OFFSET ?"
                params.append(int(offset))
        return [_row_to_session(r) for r in self._db.query_all(sql, tuple(params))]

    def status_counts(self, agent_id: str) -> dict[str, int]:
        rows = self._db.query_all(
            "SELECT status, COUNT(*) AS n FROM sessions WHERE agent_id = ? GROUP BY status",
            (agent_id,),
        )
        return {str(row["status"]): int(row["n"]) for row in rows}

    def latest_updated_at(self, agent_id: str) -> str | None:
        row = self._db.query_one(
            f"SELECT updated_at FROM sessions WHERE agent_id = ? "
            f"ORDER BY {timestamp_order_sql('updated_at')} DESC, id DESC LIMIT 1",
            (agent_id,),
        )
        return str(row["updated_at"]) if row else None


class SqliteTaskRepository:
    def __init__(self, db: SqliteDatabase) -> None:
        self._db = db

    def add(self, task: Task) -> None:
        try:
            self._db.execute(
                """
                INSERT INTO tasks (id, agent_id, session_id, title, input, status, status_reason,
                                   result, error, tool_calls, metadata, created_at, updated_at,
                                   started_at, ended_at, priority, depends_on, timeout_seconds,
                                   max_attempts, attempt, next_attempt_at, not_before)
                VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
                """,
                (
                    task.id,
                    task.agent_id,
                    task.session_id,
                    task.title,
                    json.dumps(task.input),
                    task.status.value,
                    task.status_reason,
                    json.dumps(task.result) if task.result is not None else None,
                    json.dumps(task.error) if task.error is not None else None,
                    task.tool_calls,
                    json.dumps(task.metadata),
                    format_iso(task.created_at),
                    format_iso(task.updated_at),
                    format_iso(task.started_at),
                    format_iso(task.ended_at),
                    task.priority.value,
                    json.dumps(list(task.depends_on)),
                    task.timeout_seconds,
                    task.max_attempts,
                    task.attempt,
                    format_iso(task.next_attempt_at),
                    format_iso(task.not_before),
                ),
            )
        except sqlite3.IntegrityError as exc:
            raise ConflictError(
                f"task already exists or references unknown agent/session: {task.id}"
            ) from exc

    def get(self, task_id: str) -> Task | None:
        row = self._db.query_one("SELECT * FROM tasks WHERE id = ?", (task_id,))
        return _row_to_task(row) if row else None

    def transition(self, task: Task, *, expected_status: TaskStatus) -> bool:
        """Compare-and-set: only apply if the stored status is ``expected_status``.

        This is the single write path for task lifecycle changes, so a
        concurrent cancel (or a second worker) can never be overwritten by a
        stale read-modify-write.
        """
        cursor = self._db.execute(
            """
            UPDATE tasks SET status = ?, status_reason = ?, result = ?, error = ?,
                   metadata = ?, updated_at = ?, started_at = ?, ended_at = ?,
                   next_attempt_at = ?
            WHERE id = ? AND status = ?
            """,
            (
                task.status.value,
                task.status_reason,
                json.dumps(task.result) if task.result is not None else None,
                json.dumps(task.error) if task.error is not None else None,
                json.dumps(task.metadata),
                format_iso(task.updated_at),
                format_iso(task.started_at),
                format_iso(task.ended_at),
                format_iso(task.next_attempt_at),
                task.id,
                expected_status.value,
            ),
        )
        return cursor.rowcount == 1

    def increment_tool_calls(self, task_id: str, *, delta: int, now: str) -> int:
        """Atomically add ``delta`` to the task's tool-call counter."""
        self._db.execute(
            "UPDATE tasks SET tool_calls = tool_calls + ?, updated_at = ? WHERE id = ?",
            (delta, now, task_id),
        )
        row = self._db.query_one("SELECT tool_calls FROM tasks WHERE id = ?", (task_id,))
        return int(row["tool_calls"]) if row else 0

    def list(
        self,
        *,
        agent_id: str | None = None,
        session_id: str | None = None,
        status: TaskStatus | None = None,
        limit: int | None = None,
        offset: int = 0,
    ) -> list[Task]:
        clauses: list[str] = []
        params: list[Any] = []
        if agent_id is not None:
            clauses.append("agent_id = ?")
            params.append(agent_id)
        if session_id is not None:
            clauses.append("session_id = ?")
            params.append(session_id)
        if status is not None:
            clauses.append("status = ?")
            params.append(status.value)
        where = f" WHERE {' AND '.join(clauses)}" if clauses else ""
        order = timestamp_order_sql("created_at")
        tail = ""
        if limit is not None:
            tail = " LIMIT ?"
            params.append(int(limit))
            if offset:
                tail += " OFFSET ?"
                params.append(int(offset))
        rows = self._db.query_all(
            f"SELECT * FROM tasks{where} ORDER BY {order}, id{tail}", tuple(params)
        )
        return [_row_to_task(r) for r in rows]

    def list_queued(self, *, limit: int) -> TaskList:
        schedule = timestamp_order_sql("COALESCE(not_before, created_at)")
        created = timestamp_order_sql("created_at")
        rows = self._db.query_all(
            f"""
            SELECT * FROM tasks WHERE status = 'queued'
             ORDER BY CASE priority
                          WHEN 'urgent' THEN 0
                          WHEN 'high' THEN 1
                          WHEN 'normal' THEN 2
                          ELSE 3
                      END,
                      {schedule},
                      {created}, id
             LIMIT ?
            """,
            (limit,),
        )
        return [_row_to_task(r) for r in rows]

    def count_running(self, agent_id: str) -> int:
        row = self._db.query_one(
            "SELECT COUNT(*) AS n FROM tasks WHERE agent_id = ? AND status = 'running'",
            (agent_id,),
        )
        return int(row["n"]) if row else 0

    def running_counts(self) -> dict[str, int]:
        rows = self._db.query_all(
            "SELECT agent_id, COUNT(*) AS n FROM tasks WHERE status = 'running' GROUP BY agent_id"
        )
        return {str(row["agent_id"]): int(row["n"]) for row in rows}

    def status_counts(self, agent_id: str | None = None) -> dict[str, int]:
        if agent_id is None:
            rows = self._db.query_all("SELECT status, COUNT(*) AS n FROM tasks GROUP BY status")
        else:
            rows = self._db.query_all(
                "SELECT status, COUNT(*) AS n FROM tasks WHERE agent_id = ? GROUP BY status",
                (agent_id,),
            )
        return {str(row["status"]): int(row["n"]) for row in rows}

    def count_queued(self) -> int:
        row = self._db.query_one("SELECT COUNT(*) AS n FROM tasks WHERE status = 'queued'")
        return int(row["n"]) if row else 0

    def latest_updated_at(self, agent_id: str) -> str | None:
        row = self._db.query_one(
            f"SELECT updated_at FROM tasks WHERE agent_id = ? "
            f"ORDER BY {timestamp_order_sql('updated_at')} DESC, id DESC LIMIT 1",
            (agent_id,),
        )
        return str(row["updated_at"]) if row else None

    def begin_attempt(self, task_id: str, *, now: str) -> int:
        with self._db.transaction():
            self._db.execute(
                "UPDATE tasks SET attempt = attempt + 1, updated_at = ? WHERE id = ?",
                (now, task_id),
            )
            row = self._db.query_one("SELECT attempt FROM tasks WHERE id = ?", (task_id,))
        return int(row["attempt"]) if row else 0

    def add_transition(self, transition: TaskTransition) -> TaskTransition:
        cursor = self._db.execute(
            """
            INSERT INTO task_transitions (task_id, from_status, to_status, reason, actor,
                                          trace_id, occurred_at)
            VALUES (?, ?, ?, ?, ?, ?, ?)
            """,
            (
                transition.task_id,
                transition.from_status.value if transition.from_status else None,
                transition.to_status.value,
                transition.reason,
                transition.actor,
                transition.trace_id,
                format_iso(transition.occurred_at),
            ),
        )
        return TaskTransition(
            id=int(cursor.lastrowid) if cursor.lastrowid is not None else None,
            task_id=transition.task_id,
            from_status=transition.from_status,
            to_status=transition.to_status,
            reason=transition.reason,
            actor=transition.actor,
            trace_id=transition.trace_id,
            occurred_at=transition.occurred_at,
        )

    def list_transitions(self, task_id: str) -> TaskTransitionList:
        rows = self._db.query_all(
            "SELECT * FROM task_transitions WHERE task_id = ? ORDER BY id", (task_id,)
        )
        return [_row_to_transition(r) for r in rows]

    def claim(
        self,
        task_id: str,
        *,
        started_at: str,
        now: str,
        max_running_per_agent: int | None = None,
    ) -> bool:
        """Atomically move a task QUEUED -> RUNNING for execution.

        Returns True when this caller won the claim; False when the task was
        not in ``queued`` (already claimed, running, or terminal) or when the
        agent already runs ``max_running_per_agent`` tasks.  The single
        conditional UPDATE is what prevents duplicated execution — and, with
        the per-agent guard inside the same statement, two tasks of one agent
        running at once — even with multiple runtime instances sharing the
        database.
        """
        cursor = self._db.execute(
            """
            UPDATE tasks
               SET status = 'running',
                   started_at = COALESCE(started_at, ?),
                   updated_at = ?
             WHERE id = ? AND status = 'queued'
               AND (? IS NULL
                    OR (SELECT COUNT(*) FROM tasks AS other
                         WHERE other.agent_id = tasks.agent_id
                           AND other.status = 'running') < ?)
            """,
            (started_at, now, task_id, max_running_per_agent, max_running_per_agent),
        )
        return cursor.rowcount == 1

    def reclaim_for_resume(
        self, task_id: str, *, now: str, max_running_per_agent: int | None = None
    ) -> bool:
        """Atomically move a WAITING_APPROVAL task back to RUNNING.

        The per-agent guard applies here too: resuming a parked task while the
        agent already runs another one is refused.
        """
        cursor = self._db.execute(
            """
            UPDATE tasks
               SET status = 'running', updated_at = ?
             WHERE id = ? AND status = 'waiting_approval'
               AND (? IS NULL
                    OR (SELECT COUNT(*) FROM tasks AS other
                         WHERE other.agent_id = tasks.agent_id
                           AND other.status = 'running') < ?)
            """,
            (now, task_id, max_running_per_agent, max_running_per_agent),
        )
        return cursor.rowcount == 1


class SqliteTaskAttemptRepository:
    def __init__(self, db: SqliteDatabase) -> None:
        self._db = db

    def add(self, attempt: TaskAttempt) -> TaskAttempt:
        try:
            cursor = self._db.execute(
                """
                INSERT INTO task_attempts (task_id, attempt, status, reason, error, result,
                                           started_at, ended_at)
                VALUES (?, ?, ?, ?, ?, ?, ?, ?)
                """,
                (
                    attempt.task_id,
                    attempt.attempt,
                    attempt.status,
                    attempt.reason,
                    json.dumps(attempt.error) if attempt.error is not None else None,
                    json.dumps(attempt.result) if attempt.result is not None else None,
                    format_iso(attempt.started_at),
                    format_iso(attempt.ended_at),
                ),
            )
        except sqlite3.IntegrityError as exc:
            raise ConflictError(
                f"attempt {attempt.attempt} already recorded for task {attempt.task_id}"
            ) from exc
        return TaskAttempt(
            id=int(cursor.lastrowid) if cursor.lastrowid is not None else None,
            task_id=attempt.task_id,
            attempt=attempt.attempt,
            status=attempt.status,
            reason=attempt.reason,
            error=attempt.error,
            result=attempt.result,
            started_at=attempt.started_at,
            ended_at=attempt.ended_at,
        )

    def finish(
        self,
        task_id: str,
        attempt: int,
        *,
        status: str,
        ended_at: str,
        reason: str | None = None,
        error: dict[str, Any] | None = None,
        result: dict[str, Any] | None = None,
    ) -> bool:
        """Close an attempt row.  Only an attempt still ``running`` can be closed."""
        cursor = self._db.execute(
            """
            UPDATE task_attempts
               SET status = ?, reason = ?, error = ?, result = ?, ended_at = ?
             WHERE task_id = ? AND attempt = ? AND status = 'running'
            """,
            (
                status,
                reason,
                json.dumps(error) if error is not None else None,
                json.dumps(result) if result is not None else None,
                ended_at,
                task_id,
                attempt,
            ),
        )
        return cursor.rowcount == 1

    def list(self, task_id: str) -> TaskAttemptList:
        rows = self._db.query_all(
            "SELECT * FROM task_attempts WHERE task_id = ? ORDER BY attempt", (task_id,)
        )
        return [_row_to_attempt(r) for r in rows]

    def latest(self, task_id: str) -> TaskAttempt | None:
        row = self._db.query_one(
            "SELECT * FROM task_attempts WHERE task_id = ? ORDER BY attempt DESC LIMIT 1",
            (task_id,),
        )
        return _row_to_attempt(row) if row else None


class SqliteTaskStepRepository:
    def __init__(self, db: SqliteDatabase) -> None:
        self._db = db

    def add_many(self, steps: list[TaskStep]) -> None:
        if not steps:
            return
        with self._db.transaction():
            self._db.executemany(
                """
                INSERT INTO task_steps (id, task_id, position, step_id, tool, arguments,
                                        depends_on, status, attempt, approval_id, execution_id,
                                        output, error, started_at, ended_at, updated_at)
                VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
                """,
                [
                    (
                        step.id,
                        step.task_id,
                        step.position,
                        step.step_id,
                        step.tool,
                        json.dumps(step.arguments),
                        json.dumps(list(step.depends_on)),
                        step.status.value,
                        step.attempt,
                        step.approval_id,
                        step.execution_id,
                        json.dumps(step.output) if step.output is not None else None,
                        json.dumps(step.error) if step.error is not None else None,
                        format_iso(step.started_at),
                        format_iso(step.ended_at),
                        format_iso(step.updated_at),
                    )
                    for step in steps
                ],
            )

    def list(self, task_id: str) -> TaskStepList:
        rows = self._db.query_all(
            "SELECT * FROM task_steps WHERE task_id = ? ORDER BY position", (task_id,)
        )
        return [_row_to_step(r) for r in rows]

    def get(self, task_id: str, position: int) -> TaskStep | None:
        row = self._db.query_one(
            "SELECT * FROM task_steps WHERE task_id = ? AND position = ?", (task_id, position)
        )
        return _row_to_step(row) if row else None

    def update(self, step: TaskStep, *, expected_status: StepStatus) -> bool:
        cursor = self._db.execute(
            """
            UPDATE task_steps
               SET status = ?, attempt = ?, approval_id = ?, execution_id = ?, output = ?,
                   error = ?, started_at = ?, ended_at = ?, updated_at = ?
             WHERE id = ? AND status = ?
            """,
            (
                step.status.value,
                step.attempt,
                step.approval_id,
                step.execution_id,
                json.dumps(step.output) if step.output is not None else None,
                json.dumps(step.error) if step.error is not None else None,
                format_iso(step.started_at),
                format_iso(step.ended_at),
                format_iso(step.updated_at),
                step.id,
                expected_status.value,
            ),
        )
        return cursor.rowcount == 1


class SqliteApprovalRepository:
    def __init__(self, db: SqliteDatabase) -> None:
        self._db = db

    def add(self, approval: Approval) -> None:
        try:
            self._db.execute(
                """
                INSERT INTO approvals (id, agent_id, task_id, session_id, tool_name, arguments,
                                       status, reason, requested_at, expires_at, decided_at,
                                       decided_by, decision_reason, risk, binding_json,
                                       consumption_token)
                VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
                """,
                (
                    approval.id,
                    approval.agent_id,
                    approval.task_id,
                    approval.session_id,
                    approval.tool_name,
                    json.dumps(approval.arguments),
                    approval.status.value,
                    approval.reason,
                    format_iso(approval.requested_at),
                    format_iso(approval.expires_at),
                    format_iso(approval.decided_at),
                    approval.decided_by,
                    approval.decision_reason,
                    approval.risk,
                    (
                        json.dumps(approval.binding, sort_keys=True)
                        if approval.binding is not None
                        else None
                    ),
                    approval.consumption_token,
                ),
            )
        except sqlite3.IntegrityError as exc:
            raise ConflictError(f"approval already exists: {approval.id}") from exc

    def get(self, approval_id: str) -> Approval | None:
        row = self._db.query_one("SELECT * FROM approvals WHERE id = ?", (approval_id,))
        return _row_to_approval(row) if row else None

    def transition_status(
        self,
        approval_id: str,
        *,
        from_status: ApprovalStatus,
        to_status: ApprovalStatus,
        decided_at: str | None = None,
        decided_by: str | None = None,
        decision_reason: str | None = None,
        consumption_token: str | None = None,
    ) -> bool:
        """Atomic conditional status change (compare-and-set on ``from_status``)."""
        cursor = self._db.execute(
            """
            UPDATE approvals
               SET status = ?, decided_at = ?, decided_by = ?, decision_reason = ?,
                   consumption_token = ?
             WHERE id = ? AND status = ?
            """,
            (
                to_status.value,
                decided_at,
                decided_by,
                decision_reason,
                consumption_token,
                approval_id,
                from_status.value,
            ),
        )
        return cursor.rowcount == 1

    def list(
        self,
        *,
        task_id: str | None = None,
        agent_id: str | None = None,
        status: ApprovalStatus | None = None,
        limit: int | None = None,
        offset: int = 0,
    ) -> list[Approval]:
        clauses: list[str] = []
        params: list[Any] = []
        if task_id is not None:
            clauses.append("task_id = ?")
            params.append(task_id)
        if agent_id is not None:
            clauses.append("agent_id = ?")
            params.append(agent_id)
        if status is not None:
            clauses.append("status = ?")
            params.append(status.value)
        where = f" WHERE {' AND '.join(clauses)}" if clauses else ""
        tail = ""
        if limit is not None:
            tail = " LIMIT ?"
            params.append(int(limit))
            if offset:
                tail += " OFFSET ?"
                params.append(int(offset))
        # ORDER BY rowid = insertion order.  This keeps "latest approval" lookups
        # deterministic even when two approvals share a requested_at timestamp
        # (for example under a manual clock in tests).
        rows = self._db.query_all(
            f"SELECT * FROM approvals{where} ORDER BY rowid{tail}", tuple(params)
        )
        return [_row_to_approval(r) for r in rows]


class SqliteToolExecutionRepository:
    def __init__(self, db: SqliteDatabase) -> None:
        self._db = db

    def add(self, execution: ToolExecution) -> None:
        self._db.execute(
            """
            INSERT INTO tool_executions (id, task_id, agent_id, tool_name, arguments, ok, output,
                                         error, duration_ms, approval_id, trace_id, created_at)
            VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
            """,
            (
                execution.id,
                execution.task_id,
                execution.agent_id,
                execution.tool_name,
                json.dumps(execution.arguments),
                1 if execution.ok else 0,
                json.dumps(execution.output) if execution.output is not None else None,
                json.dumps(execution.error) if execution.error is not None else None,
                execution.duration_ms,
                execution.approval_id,
                execution.trace_id,
                format_iso(execution.created_at),
            ),
        )

    def list(
        self, *, task_id: str | None = None, agent_id: str | None = None
    ) -> list[ToolExecution]:
        clauses: list[str] = []
        params: list[Any] = []
        if task_id is not None:
            clauses.append("task_id = ?")
            params.append(task_id)
        if agent_id is not None:
            clauses.append("agent_id = ?")
            params.append(agent_id)
        where = f" WHERE {' AND '.join(clauses)}" if clauses else ""
        # rowid breaks ties by insertion order when timestamps are equal
        rows = self._db.query_all(
            f"SELECT * FROM tool_executions{where} ORDER BY created_at, rowid", tuple(params)
        )
        return [_row_to_tool_execution(r) for r in rows]


class SqliteEventRepository:
    def __init__(self, db: SqliteDatabase) -> None:
        self._db = db

    def add(self, event: EventRecord) -> EventRecord:
        cursor = self._db.execute(
            """
            INSERT INTO events (event_type, aggregate_type, aggregate_id, payload, trace_id,
                                occurred_at)
            VALUES (?, ?, ?, ?, ?, ?)
            """,
            (
                event.event_type,
                event.aggregate_type,
                event.aggregate_id,
                json.dumps(event.payload),
                event.trace_id,
                format_iso(event.occurred_at),
            ),
        )
        return EventRecord(
            id=int(cursor.lastrowid) if cursor.lastrowid is not None else None,
            event_type=event.event_type,
            aggregate_type=event.aggregate_type,
            aggregate_id=event.aggregate_id,
            payload=event.payload,
            trace_id=event.trace_id,
            occurred_at=event.occurred_at,
        )

    def list(
        self,
        *,
        aggregate_id: str | None = None,
        aggregate_type: str | None = None,
        event_type: str | None = None,
        event_types: Collection[str] | None = None,
        after_id: int | None = None,
        limit: int = 1000,
        offset: int = 0,
    ) -> list[EventRecord]:
        clauses: list[str] = []
        params: list[Any] = []
        if aggregate_id is not None:
            clauses.append("aggregate_id = ?")
            params.append(aggregate_id)
        if aggregate_type is not None:
            clauses.append("aggregate_type = ?")
            params.append(aggregate_type)
        if event_type is not None:
            clauses.append("event_type = ?")
            params.append(event_type)
        if event_types is not None:
            wanted = sorted(set(event_types))
            if not wanted:
                return []
            clauses.append(f"event_type IN ({', '.join('?' * len(wanted))})")
            params.extend(wanted)
        if after_id is not None:
            clauses.append("id > ?")
            params.append(int(after_id))
        where = f" WHERE {' AND '.join(clauses)}" if clauses else ""
        params.append(int(limit))
        tail = " LIMIT ?"
        if offset:
            tail += " OFFSET ?"
            params.append(int(offset))
        rows = self._db.query_all(f"SELECT * FROM events{where} ORDER BY id{tail}", tuple(params))
        return [_row_to_event(r) for r in rows]


class SqliteMessageRepository:
    def __init__(self, db: SqliteDatabase) -> None:
        self._db = db

    def add(self, message: Message) -> Message:
        try:
            self._db.execute(
                """
                INSERT INTO messages (id, session_id, task_id, role, content, tool_calls,
                                      metadata, dedupe_key, created_at)
                VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?)
                """,
                (
                    message.id,
                    message.session_id,
                    message.task_id,
                    message.role,
                    message.content,
                    json.dumps(message.tool_calls),
                    json.dumps(message.metadata),
                    message.dedupe_key,
                    format_iso(message.created_at),
                ),
            )
        except sqlite3.IntegrityError:
            existing = None
            if message.dedupe_key is not None:
                row = self._db.query_one(
                    "SELECT * FROM messages WHERE session_id = ? AND dedupe_key = ?",
                    (message.session_id, message.dedupe_key),
                )
                existing = _row_to_message(row) if row else None
            if existing is not None:
                return existing
            raise
        return message

    def get_by_dedupe(self, *, session_id: str, dedupe_key: str) -> Message | None:
        row = self._db.query_one(
            "SELECT * FROM messages WHERE session_id = ? AND dedupe_key = ?",
            (session_id, dedupe_key),
        )
        return _row_to_message(row) if row else None

    def list(self, *, session_id: str, limit: int = 500, offset: int = 0) -> MessageList:
        rows = self._db.query_all(
            "SELECT * FROM messages WHERE session_id = ? ORDER BY rowid DESC LIMIT ? OFFSET ?",
            (session_id, int(limit), int(offset)),
        )
        # newest-first fetch, returned oldest-first (conversation order)
        return [_row_to_message(r) for r in reversed(rows)]

    def count(self, *, session_id: str) -> int:
        row = self._db.query_one(
            "SELECT COUNT(*) AS n FROM messages WHERE session_id = ?", (session_id,)
        )
        return int(row["n"]) if row else 0


class SqliteModelInvocationRepository:
    def __init__(self, db: SqliteDatabase) -> None:
        self._db = db

    def add(self, invocation: ModelInvocation) -> None:
        self._db.execute(
            """
            INSERT INTO model_invocations (id, request_id, task_id, session_id, agent_id,
                                           provider, model, status, request_status,
                                           response_status, finish_reason,
                                           provider_request_id, usage, latency_ms, attempts,
                                           retry_count, error_code, error_classification,
                                           error_message, routing, streamed, created_at)
            VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
            """,
            (
                invocation.id,
                invocation.request_id,
                invocation.task_id,
                invocation.session_id,
                invocation.agent_id,
                invocation.provider,
                invocation.model,
                invocation.status,
                invocation.request_status,
                invocation.response_status,
                invocation.finish_reason,
                invocation.provider_request_id,
                json.dumps(invocation.usage) if invocation.usage is not None else None,
                invocation.latency_ms,
                invocation.attempts,
                invocation.retry_count,
                invocation.error_code,
                invocation.error_classification,
                invocation.error_message,
                json.dumps(invocation.routing),
                1 if invocation.streamed else 0,
                format_iso(invocation.created_at),
            ),
        )

    def get(self, invocation_id: str) -> ModelInvocation | None:
        row = self._db.query_one("SELECT * FROM model_invocations WHERE id = ?", (invocation_id,))
        return _row_to_model_invocation(row) if row else None

    def list(
        self, *, task_id: str | None = None, session_id: str | None = None
    ) -> ModelInvocationList:
        clauses: list[str] = []
        params: list[Any] = []
        if task_id is not None:
            clauses.append("task_id = ?")
            params.append(task_id)
        if session_id is not None:
            clauses.append("session_id = ?")
            params.append(session_id)
        where = f" WHERE {' AND '.join(clauses)}" if clauses else ""
        rows = self._db.query_all(
            f"SELECT * FROM model_invocations{where} ORDER BY rowid", tuple(params)
        )
        return [_row_to_model_invocation(r) for r in rows]


class SqliteToolProposalRepository:
    def __init__(self, db: SqliteDatabase) -> None:
        self._db = db

    def add(self, proposal: ToolProposal) -> None:
        self._db.execute(
            """
            INSERT INTO tool_proposals (id, task_id, session_id, agent_id, model_invocation_id,
                                        position, tool_name, arguments, status, approval_id,
                                        execution_id, created_at, updated_at)
            VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
            """,
            (
                proposal.id,
                proposal.task_id,
                proposal.session_id,
                proposal.agent_id,
                proposal.model_invocation_id,
                proposal.position,
                proposal.tool_name,
                json.dumps(proposal.arguments),
                proposal.status.value,
                proposal.approval_id,
                proposal.execution_id,
                format_iso(proposal.created_at),
                format_iso(proposal.updated_at),
            ),
        )

    def get(self, proposal_id: str) -> ToolProposal | None:
        row = self._db.query_one("SELECT * FROM tool_proposals WHERE id = ?", (proposal_id,))
        return _row_to_tool_proposal(row) if row else None

    def list(self, *, task_id: str | None = None) -> ToolProposalList:
        if task_id is None:
            rows = self._db.query_all("SELECT * FROM tool_proposals ORDER BY rowid")
        else:
            rows = self._db.query_all(
                "SELECT * FROM tool_proposals WHERE task_id = ? ORDER BY position, rowid",
                (task_id,),
            )
        return [_row_to_tool_proposal(r) for r in rows]

    def transition_status(
        self,
        proposal_id: str,
        *,
        from_status: ProposalStatus,
        to_status: ProposalStatus,
        approval_id: str | None = None,
        execution_id: str | None = None,
        updated_at: str,
    ) -> bool:
        """Atomic compare-and-set on proposal status; terminal states are immutable."""
        if from_status in TERMINAL_PROPOSAL_STATUSES:
            return False
        if to_status in TERMINAL_PROPOSAL_STATUSES and from_status not in (
            ProposalStatus.PENDING,
            ProposalStatus.AWAITING_APPROVAL,
        ):
            return False
        cursor = self._db.execute(
            """
            UPDATE tool_proposals
               SET status = ?,
                   approval_id = COALESCE(?, approval_id),
                   execution_id = COALESCE(?, execution_id),
                   updated_at = ?
             WHERE id = ? AND status = ?
            """,
            (
                to_status.value,
                approval_id,
                execution_id,
                updated_at,
                proposal_id,
                from_status.value,
            ),
        )
        return cursor.rowcount == 1


class SqliteUnitOfWork:
    """Groups the repositories; offers a transaction context for multi-write operations."""

    def __init__(self, db: SqliteDatabase) -> None:
        self.db = db
        self.agents: SqliteAgentRepository = SqliteAgentRepository(db)
        self.sessions: SqliteSessionRepository = SqliteSessionRepository(db)
        self.tasks: SqliteTaskRepository = SqliteTaskRepository(db)
        self.attempts: SqliteTaskAttemptRepository = SqliteTaskAttemptRepository(db)
        self.steps: SqliteTaskStepRepository = SqliteTaskStepRepository(db)
        self.approvals: SqliteApprovalRepository = SqliteApprovalRepository(db)
        self.executions: SqliteToolExecutionRepository = SqliteToolExecutionRepository(db)
        self.events: SqliteEventRepository = SqliteEventRepository(db)
        self.messages: SqliteMessageRepository = SqliteMessageRepository(db)
        self.model_invocations: SqliteModelInvocationRepository = SqliteModelInvocationRepository(
            db
        )
        self.proposals: SqliteToolProposalRepository = SqliteToolProposalRepository(db)

    def transaction(self) -> Any:
        return self.db.transaction()

    def close(self) -> None:
        self.db.close()


class UnitOfWork(Protocol):
    @property
    def agents(self) -> AgentRepository: ...

    @property
    def sessions(self) -> SessionRepository: ...

    @property
    def tasks(self) -> TaskRepository: ...

    @property
    def attempts(self) -> TaskAttemptRepository: ...

    @property
    def steps(self) -> TaskStepRepository: ...

    @property
    def approvals(self) -> ApprovalRepository: ...

    @property
    def executions(self) -> ToolExecutionRepository: ...

    @property
    def events(self) -> EventRepository: ...

    @property
    def messages(self) -> MessageRepository: ...

    @property
    def model_invocations(self) -> ModelInvocationRepository: ...

    @property
    def proposals(self) -> ToolProposalRepository: ...

    def transaction(self) -> AbstractContextManager[Any]:
        """Unit of work for multi-write operations (rolls back on error)."""
        ...

    def close(self) -> None: ...
