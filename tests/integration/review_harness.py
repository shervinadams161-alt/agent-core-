"""Scripted workers for review and conflict-resolution tests.

No model and no network. A worker is a plain callable with the supervisor's executor
signature. Specialists answer with a SpecialistReport, reviewers with review JSON, and
revision requests with the revised report the test configured. Every call is recorded,
so a test can assert who was asked what.
"""

from __future__ import annotations

import json
import os
import threading
import time
from typing import Any

from agent_core.multi_agent import AgentProfile, AgentRole, CapabilityRegistry
from agent_core.multi_agent.contracts import SpecialistReport

SPECIALIST_CAP = "report.emit"
REVIEWER_CAP = "reviewer"


def report(conclusion: str | None, sources: list[str], key: str = "market") -> SpecialistReport:
    """A specialist report that agrees with ``conclusion`` on ``key`` from ``sources``."""
    evidence = [
        {
            "claim_key": key,
            "value": conclusion or "",
            "kind": "fact",
            "sources": sources,
            "confidence": 1.0,
            "age_days": 1.0,
        }
    ]
    return SpecialistReport.from_dict(
        {"stance": "agree", "conclusion": conclusion, "evidence": evidence, "rationale": "r"}
    )


def review_text(
    kind: str,
    stance: str,
    reviewed: str | None,
    sources: list[str] | None = None,
    *,
    findings: list[dict[str, Any]] | None = None,
) -> str:
    """The JSON form a reviewer returns. The supervisor parses it back into a ReviewReport."""
    evidence = []
    if sources:
        evidence.append(
            {
                "claim_key": "market",
                "value": reviewed or "",
                "kind": "fact",
                "sources": sources,
                "confidence": 1.0,
                "age_days": 1.0,
            }
        )
    return json.dumps(
        {
            "type": "review",
            "kind": kind,
            "stance": stance,
            "reviewed_conclusion": reviewed,
            "confidence": 0.9,
            "findings": findings or [],
            "evidence": evidence,
            "recommendations": [],
            "rationale": "checked",
        },
        sort_keys=True,
    )


class ScriptedWorkers:
    """Routes each step to the configured behaviour of the agent that receives it."""

    def __init__(self) -> None:
        #: agent -> the SpecialistReport it returns for an ordinary step.
        self.specialists: dict[str, SpecialistReport] = {}
        #: agent -> sources its review cites and its stance ("approve" / "reject" / "abstain").
        self.reviewers: dict[str, dict[str, Any]] = {}
        #: agent -> the revised SpecialistReport it returns for a revision request.
        self.revisions: dict[str, SpecialistReport] = {}
        #: agent -> seconds to sleep before answering (timeout tests).
        self.delay: dict[str, float] = {}
        #: (agent, step_id) for every call, in arrival order.
        self.calls: list[tuple[str, str]] = []
        #: When a step id starts with this prefix, the process exits at once (crash tests).
        self.crash_prefix: str | None = None
        self._lock = threading.Lock()

    def __call__(self, profile: AgentProfile, step_id: str, payload: Any) -> Any:
        agent = profile.agent_id
        with self._lock:
            self.calls.append((agent, step_id))
        if self.crash_prefix and step_id.startswith(self.crash_prefix):
            os._exit(17)
        if self.delay.get(agent):
            time.sleep(self.delay[agent])
        if "review" in payload:
            return self._review(agent, payload["review"])
        if "revision" in payload or (
            isinstance(payload.get("arguments"), dict) and "revision" in payload["arguments"]
        ):
            return self.revisions.get(agent, self.specialists[agent])
        return self.specialists[agent]

    def _review(self, agent: str, review: dict[str, Any]) -> str:
        spec = self.reviewers[agent]
        return review_text(
            review["kind"],
            spec.get("stance", "approve"),
            review["conclusion"],
            spec.get("sources"),
            findings=spec.get("findings"),
        )

    def called(self, prefix: str) -> list[tuple[str, str]]:
        return [c for c in self.calls if c[1].startswith(prefix)]


def build_registry(specialists: dict[str, set[str]]) -> CapabilityRegistry:
    """Register agents with the capabilities given (agent -> capabilities)."""
    registry = CapabilityRegistry()
    for agent, caps in specialists.items():
        registry.register(
            AgentProfile(
                agent_id=agent,
                role=AgentRole.EXECUTOR,
                capabilities=frozenset(caps),
                max_concurrent=4,
            )
        )
    return registry
