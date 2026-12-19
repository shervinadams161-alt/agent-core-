"""Durable requester/session/task contexts for supervisor coordination approvals."""

from __future__ import annotations

import uuid
from typing import Any

from ..agents.service import RegisterAgentRequest
from ..persistence.database import SqliteDatabase
from .approval_gate import DelegationApprovalGate


class CoordinationGateContexts:
    """Attach one stable approval owner to each coordination ID.

    The context is created once, inside the same SQLite write lock as the lookup.  A
    retry or a new process therefore resumes the same approval task instead of creating
    an unrelated owner and losing the pending/approved state.
    """

    def __init__(
        self,
        *,
        db: SqliteDatabase,
        agents: Any,
        sessions: Any,
        tasks: Any,
        approvals: Any,
    ) -> None:
        self._db = db
        self._agents = agents
        self._sessions = sessions
        self._tasks = tasks
        self._approvals = approvals

    def gate(self, coordination_id: str, *, create: bool = False) -> DelegationApprovalGate | None:
        if not coordination_id or not coordination_id.strip():
            raise ValueError("coordination_id must be non-empty")
        with self._db.transaction():
            row = self._db.query_one(
                "SELECT requester_agent_id, session_id, task_id "
                "FROM coordination_gate_contexts WHERE coordination_id = ?",
                (coordination_id,),
            )
            if row is None:
                if not create:
                    return None
                # Keep the original name for new contexts.  A pruned coordination id
                # can leave its audit agent behind; use a fresh internal owner rather
                # than letting old pending approvals authorize the new mission.
                name = f"coordination-gate-{coordination_id}"
                if self._db.query_one("SELECT 1 FROM agents WHERE name = ?", (name,)) is not None:
                    name = f"coordination-gate-{uuid.uuid4().hex}"
                agent = self._agents.register(RegisterAgentRequest(name=name, activate=True))
                session = self._sessions.create(agent_id=agent.id)
                self._sessions.activate(session.id)
                task = self._tasks.create(
                    agent_id=agent.id,
                    session_id=session.id,
                    title=f"approvals for coordination {coordination_id}",
                    input={"tool": "none", "arguments": {}},
                )
                self._db.execute(
                    "INSERT INTO coordination_gate_contexts "
                    "(coordination_id, requester_agent_id, session_id, task_id) "
                    "VALUES (?, ?, ?, ?)",
                    (coordination_id, agent.id, session.id, task.id),
                )
                context = {
                    "requester_agent_id": agent.id,
                    "session_id": session.id,
                    "task_id": task.id,
                }
            else:
                context = dict(row)
        return DelegationApprovalGate(
            self._approvals,
            requester_agent_id=context["requester_agent_id"],
            session_id=context["session_id"],
            task_id=context["task_id"],
        )


__all__ = ["CoordinationGateContexts"]
