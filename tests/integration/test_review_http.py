"""Independent review and conflict resolution over ``POST /v1/supervisor/coordinate``.

This is the real HTTP path: the router, the Supervisor, the AgentService, TaskService and
SequentialRuntime. Specialists and reviewers are registered agents that run deterministic
tools. Only the content the tools return is scripted.
"""

from __future__ import annotations

import json
from collections.abc import Mapping
from typing import Any

import pytest

from agent_core.agents.service import RegisterAgentRequest
from agent_core.api.router import Request
from agent_core.api.server import create_server
from agent_core.bootstrap import Container
from agent_core.multi_agent import DelegatedStep
from agent_core.multi_agent.decision import DecisionPolicy
from agent_core.multi_agent.review import ReviewPolicy
from agent_core.tools.base import ToolContext, ToolResult, ToolSpec

AUTH = {"authorization": "Bearer test-token", "x-operator-key": "test-operator-key"}
SRC_A = ["https://ex.test/a1", "https://ex.test/a2"]
SRC_B = ["https://ex.test/b1", "https://ex.test/b2"]
SRC_C = ["https://ex.test/c1", "https://ex.test/c2"]
SRC_D = ["https://ex.test/d1", "https://ex.test/d2"]
SRC_E = ["https://ex.test/e1", "https://ex.test/e2"]


def _report(conclusion: str, sources: list[str]) -> dict[str, Any]:
    return {
        "stance": "agree",
        "conclusion": conclusion,
        "evidence": [
            {
                "claim_key": "market",
                "value": conclusion,
                "kind": "fact",
                "sources": sources,
                "confidence": 1.0,
                "age_days": 1.0,
            }
        ],
        "rationale": "r",
    }


class SpecialistTool:
    """Returns each specialist's report, or its revised report when a revision is requested."""

    def __init__(self) -> None:
        self.initial: dict[str, dict[str, Any]] = {}
        self.revised: dict[str, dict[str, Any]] = {}
        #: agent id -> the name the test registered it under.
        self.names: dict[str, str] = {}
        #: (name, was_revision_request) per call.
        self.calls: list[tuple[str, bool]] = []
        self.spec = ToolSpec(
            name="report.emit",
            description="Return this specialist's structured report.",
            input_schema={
                "type": "object",
                "properties": {
                    "report": {"type": "object", "additionalProperties": True},
                    "revision": {"type": "object", "additionalProperties": True},
                },
                "additionalProperties": False,
            },
            tags=("mock", "safe"),
        )

    def execute(self, arguments: Mapping[str, Any], context: ToolContext) -> ToolResult:
        name = self.names.get(context.agent_id, context.agent_id)
        revising = "revision" in arguments
        self.calls.append((name, revising))
        source = self.revised if revising and name in self.revised else self.initial
        return ToolResult.success(dict(source[name]))


class ReviewerTool:
    """Returns a review of the conclusion it was asked to judge, per reviewer."""

    def __init__(self) -> None:
        self.spec_by_name: dict[str, dict[str, Any]] = {}
        self.names: dict[str, str] = {}
        self.calls: list[str] = []
        self.spec = ToolSpec(
            name="review.emit",
            description="Review a proposed conclusion and return a structured review.",
            input_schema={
                "type": "object",
                "properties": {"review": {"type": "object", "additionalProperties": True}},
                "required": ["review"],
                "additionalProperties": False,
            },
            tags=("mock", "safe"),
        )

    def execute(self, arguments: Mapping[str, Any], context: ToolContext) -> ToolResult:
        name = self.names.get(context.agent_id, context.agent_id)
        self.calls.append(name)
        spec = self.spec_by_name[name]
        review = arguments["review"]
        evidence = []
        if spec.get("sources"):
            evidence.append(
                {
                    "claim_key": "market",
                    "value": review["conclusion"],
                    "kind": "fact",
                    "sources": spec["sources"],
                    "confidence": 1.0,
                    "age_days": 1.0,
                }
            )
        return ToolResult.success(
            {
                "type": "review",
                "kind": review["kind"],
                "stance": spec["stance"],
                "reviewed_conclusion": review["conclusion"],
                "confidence": 0.9,
                "findings": spec.get("findings", []),
                "evidence": evidence,
                "recommendations": [],
                "rationale": "checked",
            }
        )


def _agent(container: Container, name: str, tool: str, capability: str) -> str:
    agent = container.agents.register(
        RegisterAgentRequest(
            name=name,
            allowed_tools=frozenset({tool}),
            capabilities=(capability,),
        )
    )
    container.supervisor.registry.sync_from_agent_service(container.agents)
    return agent.id


@pytest.fixture()
def review_container(container: Container) -> tuple[Container, SpecialistTool, ReviewerTool]:
    """Two specialists registered. Reviewers are added per test with ``add_reviewers``."""
    specialists = SpecialistTool()
    reviewers = ReviewerTool()
    container.registry.register(specialists)
    container.registry.register(reviewers)
    for name, cap in (("sp-a", "cap-a"), ("sp-b", "cap-b")):
        specialists.names[_agent(container, name, "report.emit", cap)] = name
    return container, specialists, reviewers


def add_reviewers(container: Container, reviewers: ReviewerTool) -> None:
    for name in ("rv-1", "rv-2"):
        reviewers.names[_agent(container, name, "review.emit", "reviewer")] = name


def _steps(*, idempotent: bool = True) -> list[dict[str, Any]]:
    return [
        {
            "step_id": "s1",
            "required_capability": "cap-a",
            "payload": {"tool": "report.emit", "arguments": {}},
            "idempotent": idempotent,
        },
        {
            "step_id": "s2",
            "required_capability": "cap-b",
            "payload": {"tool": "report.emit", "arguments": {}},
            "idempotent": idempotent,
        },
    ]


def _review_policy(**overrides: Any) -> dict[str, Any]:
    base: dict[str, Any] = {
        "kinds": ["factual"],
        "reviewers_per_kind": 2,
        "quorum": 2,
        "review_tool": "review.emit",
        "reviewer_capability": "reviewer",
        "max_resolution_rounds": 2,
    }
    base.update(overrides)
    return base


def _policy() -> dict[str, Any]:
    return {"min_specialists": 2, "min_voters": 2, "min_sources_per_key": 2}


def _call(container: Container, body: dict[str, Any]) -> tuple[int, Any]:
    server = create_server(container)
    try:
        request = Request(
            method="POST",
            path="/v1/supervisor/coordinate",
            headers={k.lower(): v for k, v in AUTH.items()},
            body=json.dumps(body).encode(),
        )
        response = server.handle(request)
        return response.status, response.body
    finally:
        server.close()


def _agree(specialists: SpecialistTool) -> None:
    specialists.initial["sp-a"] = _report("X", SRC_A)
    specialists.initial["sp-b"] = _report("X", SRC_B)


def _approve_both(reviewers: ReviewerTool) -> None:
    reviewers.spec_by_name["rv-1"] = {"stance": "approve", "sources": SRC_C}
    reviewers.spec_by_name["rv-2"] = {"stance": "approve", "sources": SRC_D}


class TestHttpReview:
    def test_independent_approval_accepts_and_reports_the_review(self, review_container):
        container, specialists, reviewers = review_container
        add_reviewers(container, reviewers)
        _agree(specialists)
        _approve_both(reviewers)
        status, body = _call(
            container,
            {
                "steps": _steps(),
                "decision_policy": _policy(),
                "review_policy": _review_policy(),
                "deadline_seconds": 30,
            },
        )
        assert status == 200, body
        assert body["succeeded"] is True
        assert body["review_status"] == "approved"
        assert body["consensus_accepted"] is True
        assert body["decision"]["accepted"] is True
        assert body["decision"]["review"]["status"] == "approved"
        assert sorted(reviewers.calls) == ["rv-1", "rv-2"]

    def test_review_without_a_decision_policy_is_refused_before_any_work(self, review_container):
        container, specialists, reviewers = review_container
        _agree(specialists)
        status, body = _call(container, {"steps": _steps(), "review_policy": _review_policy()})
        assert status == 400, body
        assert body["error"]["code"] == "validation_error"
        assert specialists.calls == []

    def test_review_without_a_review_tool_is_refused(self, review_container):
        container, specialists, reviewers = review_container
        _agree(specialists)
        policy = _review_policy()
        del policy["review_tool"]
        status, body = _call(
            container,
            {"steps": _steps(), "decision_policy": _policy(), "review_policy": policy},
        )
        assert status == 400, body
        assert specialists.calls == []

    @pytest.mark.parametrize(
        "policy",
        [
            {"unknown_field": 1},
            {"quorum": 3, "reviewers_per_kind": 2},
            {"kinds": ["astrology"]},
            {"approval_threshold": 0.4},
            {"max_resolution_rounds": 9},
            {"reviewer_weights": {"rv-1": -1}},
        ],
    )
    def test_invalid_review_policy_is_rejected_with_a_validation_error(
        self, review_container, policy
    ):
        container, specialists, _ = review_container
        _agree(specialists)
        status, body = _call(
            container,
            {
                "steps": _steps(),
                "decision_policy": _policy(),
                "review_policy": _review_policy(**policy),
            },
        )
        assert status == 400, body
        assert body["error"]["code"] == "validation_error"
        assert specialists.calls == []

    def test_a_disputed_review_keeps_the_decision_unaccepted_and_visible(self, review_container):
        container, specialists, reviewers = review_container
        add_reviewers(container, reviewers)
        _agree(specialists)
        reviewers.spec_by_name["rv-1"] = {"stance": "approve", "sources": SRC_C}
        reviewers.spec_by_name["rv-2"] = {
            "stance": "reject",
            "sources": SRC_D,
            "findings": [{"severity": "medium", "message": "weak", "key": "market"}],
        }
        status, body = _call(
            container,
            {
                "steps": _steps(),
                "decision_policy": _policy(),
                "review_policy": _review_policy(max_resolution_rounds=0),
            },
        )
        assert status == 409, body
        assert body["review_status"] == "disputed"
        assert body["consensus_accepted"] is True  # consensus alone would have accepted it
        assert body["decision"]["accepted"] is False
        assert body["decision"]["review"]["disputed_keys"] == ["market"]

    def test_conflict_is_resolved_by_targeted_revision_over_http(self, review_container):
        container, specialists, reviewers = review_container
        add_reviewers(container, reviewers)
        specialists.initial["sp-a"] = _report("X", SRC_A)
        specialists.initial["sp-b"] = _report("Y", SRC_B)
        specialists.revised["sp-b"] = _report("X", SRC_E)
        _approve_both(reviewers)
        status, body = _call(
            container,
            {
                "steps": _steps(),
                "decision_policy": _policy(),
                "review_policy": _review_policy(),
            },
        )
        assert status == 200, body
        assert body["decision"]["accepted"] is True
        assert body["decision"]["review"]["resolution_rounds"] == 1
        # Revision requests reached exactly the two specialists that made the disputed claim.
        assert sorted(name for name, revising in specialists.calls if revising) == [
            "sp-a",
            "sp-b",
        ]

    def test_missing_reviewers_fail_closed_over_http(self, review_container):
        container, specialists, reviewers = review_container
        _agree(specialists)  # no reviewer-capable agent is registered
        status, body = _call(
            container,
            {
                "steps": _steps(),
                "decision_policy": _policy(),
                "review_policy": _review_policy(),
            },
        )
        assert status == 409, body
        assert body["review_status"] == "no_quorum"
        assert body["consensus_accepted"] is True
        assert body["decision"]["accepted"] is False
        assert reviewers.calls == []

    def test_external_reviewer_gets_only_its_exact_review_definition(self, review_container):
        container, _, reviewers = review_container
        add_reviewers(container, reviewers)
        mid = container.missions.create(
            [
                DelegatedStep(step_id="s1", required_capability="cap-a", idempotent=True),
                DelegatedStep(step_id="s2", required_capability="cap-b", idempotent=True),
            ],
            trace_id="worker-definition",
            decision_policy=DecisionPolicy.from_dict(_policy()),
            review_policy=ReviewPolicy.from_dict(_review_policy()),
        )
        container.missions.run(mid)
        assignments = container.mission_requests.list_for_mission(mid, kind="assignment")
        by_step = {row["step_id"]: row for row in assignments}
        for step_id, sources in (("s1", SRC_A), ("s2", SRC_B)):
            container.mission_requests.record_worker_result(
                mid,
                step_id,
                by_step[step_id]["agent_id"],
                correlation_id=f"result-{step_id}",
                outcome="succeeded",
                output=json.dumps(_report("X", sources)),
            )
        container.missions.run(mid)
        review_rows = [
            row
            for row in container.mission_requests.list_for_mission(mid, kind="assignment")
            if row["step_id"].startswith("review-") and row["state"] == "open"
        ]
        assert len(review_rows) == 2
        assigned = review_rows[0]
        other = review_rows[1]
        server = create_server(container)
        try:
            token = container.token_authority.issue(assigned["agent_id"], scopes=("mission:work",))
            response = server.handle(
                Request(
                    method="GET",
                    path=f"/v1/missions/{mid}/steps/{assigned['step_id']}/assignment",
                    headers={"authorization": f"Bearer {token}"},
                )
            )
            assert response.status == 200, response.body
            assert response.body["step"]["step_id"] == assigned["step_id"]
            payload = response.body["step"]["payload"]
            review = payload.get("review") or payload["arguments"]["review"]
            assert review["conclusion"] == "X"
            assert len(review["supporting_reports"]) == 2
            assert response.body["assignment"]["agent_id"] == assigned["agent_id"]

            other_token = container.token_authority.issue(
                other["agent_id"], scopes=("mission:work",)
            )
            denied = server.handle(
                Request(
                    method="GET",
                    path=f"/v1/missions/{mid}/steps/{assigned['step_id']}/assignment",
                    headers={"authorization": f"Bearer {other_token}"},
                )
            )
            assert denied.status == 403
            assert "step" not in denied.body
            assert "payload" not in denied.body
        finally:
            server.close()
