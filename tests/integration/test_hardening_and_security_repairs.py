"""Offline security and integration hardening regression tests (Priorities 1-7)."""

from __future__ import annotations

import json
import threading
import time
from dataclasses import dataclass
from pathlib import Path
from typing import Any

import pytest

from agent_core.agents import RegisterAgentRequest
from agent_core.api.server import ApiServer, Request
from agent_core.bootstrap import Container, build_container
from agent_core.config import Settings
from agent_core.errors import (
    BudgetExceededError,
    PermissionDeniedError,
    PlanningError,
)
from agent_core.memory.embeddings import EmbeddingProvider
from agent_core.memory.hybrid import HybridMemoryRetriever, MemoryConsolidator
from agent_core.memory.permissions import MemoryActor
from agent_core.models import MemoryScope
from agent_core.observability.evaluation import (
    ExecutionEvaluationCriteria,
    ExecutionEvidence,
    SystemEvaluator,
)
from agent_core.permissions.identity import TokenAuthority
from agent_core.providers.base import (
    ModelCapabilities,
    ModelMessage,
    ModelRequest,
    ModelResponse,
    ModelUsage,
)
from agent_core.providers.intelligence import (
    BudgetLedger,
    BudgetLimits,
    ModelPricing,
    PricingCatalog,
)
from agent_core.providers.registry import ProviderConfig, ProviderRegistry
from agent_core.providers.router import ModelRouter
from agent_core.reasoning.models import Plan, TaskSpec
from agent_core.tools.base import ToolSpec
from agent_core.workflow.engine import (
    SqliteWorkflowStore,
    StepExecutionRecord,
    WorkflowEngine,
    WorkflowSpec,
    WorkflowStatus,
    WorkflowStep,
    WorkflowStepContext,
)


def _api_container(tmp_path: Path, name: str = "hardening.db") -> tuple[Container, ApiServer]:
    settings = Settings(
        db_path=tmp_path / name,
        api_port=0,
        api_token="operator-secret",
        operator_key="operator-secret",
        token_signing_secret="dedicated-signing-secret-xyz",
    )
    c = build_container(settings, env={})
    return c, ApiServer(c)


def _issue_token(
    server: ApiServer, agent_id: str, scopes: list[str], ttl_seconds: int = 3600
) -> str:
    resp = server.handle(
        Request(
            method="POST",
            path="/v1/tokens",
            headers={
                "authorization": "Bearer operator-secret",
                "x-operator-key": "operator-secret",
            },
            body=json.dumps(
                {"agent_id": agent_id, "scopes": scopes, "ttl_seconds": ttl_seconds}
            ).encode(),
        )
    )
    assert resp.status == 201
    return resp.body["token"]


# ---------------------------------------------------------------------------
# Priority 1 — Authorization & Agent Ownership
# ---------------------------------------------------------------------------


def test_p1_agent_run_cannot_bypass_memory_workflow_reasoning_observability(tmp_path: Path) -> None:
    c, server = _api_container(tmp_path, "p1_scopes.db")
    try:
        ag = c.agents.register(RegisterAgentRequest(name="a1", allowed_tools=("echo",)))
        sess = c.sessions.activate(c.sessions.create(agent_id=ag.id).id)
        run_only = _issue_token(server, ag.id, ["agent:run"])

        # agent:run cannot access memory without memory:read / memory:write
        r_mem_r = server.handle(
            Request(
                method="GET",
                path=f"/v1/agents/{ag.id}/memories",
                headers={"authorization": f"Bearer {run_only}"},
            )
        )
        assert r_mem_r.status == 403

        r_mem_w = server.handle(
            Request(
                method="POST",
                path="/v1/memories",
                headers={"authorization": f"Bearer {run_only}"},
                body=json.dumps({"agent_id": ag.id, "content": "secret"}).encode(),
            )
        )
        assert r_mem_w.status == 403

        # agent:run cannot run or list workflows without workflow:run / workflow:read
        r_wf_w = server.handle(
            Request(
                method="POST",
                path="/v1/workflows",
                headers={"authorization": f"Bearer {run_only}"},
                body=json.dumps(
                    {
                        "workflow_id": "wf_unauth",
                        "agent_id": ag.id,
                        "session_id": sess.id,
                        "steps": [{"id": "s1", "tool": "echo", "arguments": {"message": "hi"}}],
                    }
                ).encode(),
            )
        )
        assert r_wf_w.status == 403

        r_wf_r = server.handle(
            Request(
                method="GET", path="/v1/workflows", headers={"authorization": f"Bearer {run_only}"}
            )
        )
        assert r_wf_r.status == 403

        # agent:run cannot read observability/evaluation
        r_ev = server.handle(
            Request(
                method="GET",
                path="/v1/evaluation/report",
                headers={"authorization": f"Bearer {run_only}"},
            )
        )
        assert r_ev.status == 403

        # agent:run cannot issue tokens (operator-only)
        r_tok = server.handle(
            Request(
                method="POST",
                path="/v1/tokens",
                headers={"authorization": f"Bearer {run_only}"},
                body=json.dumps({"agent_id": ag.id, "scopes": ["memory:read"]}).encode(),
            )
        )
        assert r_tok.status in (401, 403)
    finally:
        server.close()
        c.close()


def test_p1_cross_agent_ownership_and_token_revocation(tmp_path: Path) -> None:
    c, server = _api_container(tmp_path, "p1_owner.db")
    try:
        a1 = c.agents.register(RegisterAgentRequest(name="a1", allowed_tools=("echo",)))
        a2 = c.agents.register(RegisterAgentRequest(name="a2", allowed_tools=("echo",)))
        s1 = c.sessions.activate(c.sessions.create(agent_id=a1.id).id)
        t1 = c.tasks.create(
            agent_id=a1.id,
            session_id=s1.id,
            title="a1 private",
            input={"tool": "echo", "arguments": {"message": "x"}},
        )
        c.memories.remember(
            actor=MemoryActor.agent(a1.id),
            agent_id=a1.id,
            content="a1 private memory",
            scope=MemoryScope.AGENT,
        )

        tok2 = _issue_token(
            server,
            a2.id,
            [
                "agent:run",
                "agent:read",
                "task:read",
                "task:write",
                "session:read",
                "memory:read",
                "memory:write",
                "observability:read",
            ],
        )

        # Cross-agent task read & cancel denied
        assert (
            server.handle(
                Request(
                    method="GET",
                    path=f"/v1/tasks/{t1.id}",
                    headers={"authorization": f"Bearer {tok2}"},
                )
            ).status
            == 403
        )
        assert (
            server.handle(
                Request(
                    method="POST",
                    path=f"/v1/tasks/{t1.id}/cancel",
                    headers={"authorization": f"Bearer {tok2}"},
                )
            ).status
            == 403
        )
        # Cross-agent session & memory read/write denied
        assert (
            server.handle(
                Request(
                    method="GET",
                    path=f"/v1/sessions/{s1.id}",
                    headers={"authorization": f"Bearer {tok2}"},
                )
            ).status
            == 403
        )
        assert (
            server.handle(
                Request(
                    method="GET",
                    path=f"/v1/agents/{a1.id}/memories",
                    headers={"authorization": f"Bearer {tok2}"},
                )
            ).status
            == 403
        )
        assert (
            server.handle(
                Request(
                    method="POST",
                    path="/v1/memories",
                    headers={"authorization": f"Bearer {tok2}"},
                    body=json.dumps({"agent_id": a1.id, "content": "tamper"}).encode(),
                )
            ).status
            == 403
        )
        # Cross-agent evaluation report denied
        assert (
            server.handle(
                Request(
                    method="GET",
                    path="/v1/evaluation/report",
                    query={"task_id": [t1.id]},
                    headers={"authorization": f"Bearer {tok2}"},
                )
            ).status
            == 403
        )

        # Revoked, expired, and malformed tokens rejected
        ident2 = c.token_authority.verify(tok2)
        c.token_authority.revoke(ident2.token_id)
        assert (
            server.handle(
                Request(
                    method="GET",
                    path=f"/v1/agents/{a2.id}",
                    headers={"authorization": f"Bearer {tok2}"},
                )
            ).status
            == 401
        )

        past_auth = TokenAuthority("dedicated-signing-secret-xyz", clock=lambda: 1_000_000.0)
        expired_tok = past_auth.issue(a2.id, scopes=("agent:read",), ttl_seconds=10)
        with pytest.raises(PermissionDeniedError):
            c.token_authority.verify(expired_tok)
        assert (
            server.handle(
                Request(
                    method="GET",
                    path=f"/v1/agents/{a2.id}",
                    headers={"authorization": f"Bearer {expired_tok}"},
                )
            ).status
            == 401
        )
        assert (
            server.handle(
                Request(
                    method="GET",
                    path=f"/v1/agents/{a2.id}",
                    headers={"authorization": "Bearer malformed.token.parts"},
                )
            ).status
            == 401
        )
    finally:
        server.close()
        c.close()


# ---------------------------------------------------------------------------
# Priority 2 & 5 — Workflow Timeout, Cancellation, Uncertainty, Resume & Recovery
# ---------------------------------------------------------------------------


def test_p2_p5_workflow_timeout_cancellation_uncertainty_and_recovery(tmp_path: Path) -> None:
    c = build_container(Settings(db_path=tmp_path / "wf.db"), env={})
    try:
        store = c.workflow_store
        assert isinstance(store, SqliteWorkflowStore)
        engine = WorkflowEngine(store=store)

        # 1. Cooperative timeout & late completion + no unsafe retry/compensation on uncertain state
        comp_calls: list[str] = []
        started = threading.Event()
        release = threading.Event()

        def slow_uncooperative(
            outputs: dict[str, Any], ctx: WorkflowStepContext | None = None
        ) -> str:
            started.set()
            release.wait(timeout=1.0)
            return "late_ok"

        spec_timeout = WorkflowSpec(
            workflow_id="wf_timeout_uncertain",
            version="1.0.0",
            steps=(
                WorkflowStep(
                    step_id="s0",
                    action=lambda _o: "s0_ok",
                    compensation=lambda _out: comp_calls.append("s0"),
                ),
                WorkflowStep(
                    step_id="s1",
                    depends_on=("s0",),
                    action=slow_uncooperative,
                    timeout_s=0.05,
                    max_retries=2,
                ),
            ),
        )
        res = engine.run(spec_timeout, rollback_on_failure=True)
        assert res.status is not WorkflowStatus.SUCCEEDED
        rec = res.step_records["s1"]
        assert rec.status == "timed_out"
        assert rec.timeout_requested is True
        assert rec.execution_uncertain is True
        assert rec.attempts == 1  # no unsafe retry when execution_uncertain
        assert comp_calls == []  # compensation suppressed when state is uncertain
        assert res.compensation_suppressed is True
        assert res.step_records["s0"].compensation_status == "suppressed_uncertain"

        # Release background thread so late completion is recorded
        release.set()
        time.sleep(0.05)
        loaded = store.load("wf_timeout_uncertain")
        assert loaded is not None
        assert loaded["records"]["s1"].late_completion is True

        # 2. Cooperative cancellation propagation
        cancel_ev = threading.Event()
        coop_saw_cancel = False

        def coop_step(outputs: dict[str, Any], ctx: WorkflowStepContext) -> str:
            nonlocal coop_saw_cancel
            cancel_ev.set()
            if ctx.is_cancelled():
                coop_saw_cancel = True
                raise RuntimeError("cancelled")
            return "never"

        res_c = engine.run(
            WorkflowSpec(
                workflow_id="wf_cancel", steps=(WorkflowStep(step_id="c1", action=coop_step),)
            ),
            cancellation_event=cancel_ev,
        )
        assert res_c.status == WorkflowStatus.CANCELLED
        assert coop_saw_cancel is True
        assert res_c.step_records["c1"].cancellation_confirmed is True

        # 3. Persistent step recovery: resume skips completed steps, recovers
        # interrupted "running" steps, and rejects version mismatches.
        calls: list[str] = []
        spec_v1 = WorkflowSpec(
            workflow_id="wf_resume",
            version="1.0.0",
            steps=(
                WorkflowStep(
                    step_id="a",
                    action=lambda _o: (calls.append("a"), "A")[1],
                    idempotency_key="ik-a",
                ),
                WorkflowStep(
                    step_id="b",
                    depends_on=("a",),
                    action=lambda o: (calls.append("b"), o["a"] + "->B")[1],
                ),
            ),
        )
        r1 = engine.run(spec_v1)
        assert r1.status == WorkflowStatus.SUCCEEDED
        assert calls == ["a", "b"]

        # Simulate crash while 'b' was running
        loaded_r = store.load("wf_resume")
        assert loaded_r is not None
        recs = dict(loaded_r["records"])
        outs = dict(loaded_r["outputs"])
        outs.pop("b", None)
        recs["b"] = StepExecutionRecord(step_id="b", status="running", attempts=1)
        store.save(
            workflow_id="wf_resume",
            version="1.0.0",
            status=WorkflowStatus.RUNNING,
            outputs=outs,
            records=recs,
        )
        calls.clear()
        r2 = engine.run(spec_v1, resume=True)
        # Interrupted 'running' step must be reconciled as uncertain rather than blindly re-executed
        assert r2.execution_uncertain is True
        assert r2.step_records["b"].execution_uncertain is True
        assert calls == []  # neither 'a' (completed) nor 'b' (uncertain) was blindly re-run

        # Confirmed non-uncertain 'failed' step resumes cleanly while skipping 'a'
        recs["b"] = StepExecutionRecord(
            step_id="b", status="failed", attempts=1, execution_uncertain=False
        )
        store.save(
            workflow_id="wf_resume",
            version="1.0.0",
            status=WorkflowStatus.FAILED,
            outputs=outs,
            records=recs,
        )
        calls.clear()
        r3 = engine.run(spec_v1, resume=True)
        assert r3.status == WorkflowStatus.SUCCEEDED
        assert calls == ["b"]
        assert r3.outputs["b"] == "A->B"

        # Version mismatch on resume raises PlanningError
        spec_v2 = WorkflowSpec(
            workflow_id="wf_resume",
            version="2.0.0",
            steps=(WorkflowStep(step_id="a", action=lambda _o: "A"),),
        )
        with pytest.raises(PlanningError):
            engine.run(spec_v2, resume=True)
    finally:
        c.close()


# ---------------------------------------------------------------------------
# Priority 3 — Provider Usage, PricingCatalog & BudgetLedger Reconciliation
# ---------------------------------------------------------------------------


@dataclass
class _StubProvider:
    name: str
    model_name: str
    usage: ModelUsage
    fail: bool = False

    def models(self) -> tuple[str, ...]:
        return (self.model_name,)

    def capabilities(self, model: str | None = None) -> ModelCapabilities:
        return ModelCapabilities(max_context_tokens=8192, max_output_tokens=2048)

    def generate(self, request: ModelRequest) -> ModelResponse:
        if self.fail:
            raise RuntimeError("provider down")
        return ModelResponse(
            request_id=request.request_id,
            content="ok",
            model=request.model or self.model_name,
            provider=self.name,
            usage=self.usage,
        )

    def stream(self, request: ModelRequest):
        raise NotImplementedError


def test_p3_real_provider_cost_accounting_unknown_pricing_and_dedup() -> None:
    catalog = PricingCatalog(
        {
            "gpt-4o-mini": ModelPricing(
                input_per_1k_usd=0.00015, output_per_1k_usd=0.0006, cached_input_per_1k_usd=0.000075
            ),
            "claude-3-5-sonnet": ModelPricing(input_per_1k_usd=0.003, output_per_1k_usd=0.015),
        }
    )
    ledger = BudgetLedger(BudgetLimits(max_tokens=10_000, max_cost_usd=0.05))
    reg = ProviderRegistry()
    p1 = _StubProvider(
        name="p1",
        model_name="gpt-4o-mini",
        usage=ModelUsage(input_tokens=1000, output_tokens=500, cached_input_tokens=200),
    )
    reg.register(p1, ProviderConfig(name=p1.name, default_model=p1.model_name))
    router = ModelRouter(reg, budget_ledger=ledger, pricing_catalog=catalog)

    req = ModelRequest(
        request_id="req-cost-1",
        messages=(ModelMessage(role="user", content="hello"),),
        provider="p1",
        model="gpt-4o-mini",
        max_output_tokens=500,
    )
    estimated_result = router.generate(req)
    # non-cached input = 800 -> 0.8 * 0.00015 = 0.00012; cached = 200
    # -> 0.2 * 0.000075 = 0.000015; output = 500 -> 0.5 * 0.0006 = 0.0003
    expected_cost = round(0.00012 + 0.000015 + 0.0003, 6)
    recs = ledger.usage_records()
    assert (
        recs[-1].actual_cost_usd is None
    )  # catalog pricing is an estimate, not provider-billed cost
    assert recs[-1].cost_status == "estimated"
    assert recs[-1].estimated_cost_usd is not None
    assert abs(recs[-1].estimated_cost_usd - expected_cost) < 1e-6
    assert estimated_result.cost_status == "estimated"
    assert estimated_result.actual_cost_usd is None
    assert estimated_result.cost_estimate_usd == recs[-1].estimated_cost_usd
    snapshot = ledger.snapshot()
    assert abs(snapshot.used_cost_usd - expected_cost) < 1e-6
    assert abs(snapshot.estimated_cost_usd - expected_cost) < 1e-6
    assert snapshot.reported_actual_cost_usd == 0

    # Duplicate request_id does not double-charge
    router.generate(req)
    assert abs(ledger.snapshot().used_cost_usd - expected_cost) < 1e-6

    # A provider-reported bill remains distinct from catalog estimates.
    actual_provider = _StubProvider(
        name="pactual",
        model_name="gpt-4o-mini",
        usage=ModelUsage(
            input_tokens=100,
            output_tokens=20,
            actual_cost_usd=0.012,
        ),
    )
    reg.register(
        actual_provider,
        ProviderConfig(name=actual_provider.name, default_model=actual_provider.model_name),
    )
    actual_result = router.generate(
        ModelRequest(
            request_id="req-cost-actual",
            messages=(ModelMessage(role="user", content="actual billed cost"),),
            provider="pactual",
            model="gpt-4o-mini",
            max_output_tokens=20,
        )
    )
    actual_record = ledger.usage_records()[-1]
    assert actual_record.cost_status == "actual_reported"
    assert actual_record.actual_cost_usd == 0.012
    assert actual_record.estimated_cost_usd is not None
    assert actual_result.actual_cost_usd == 0.012
    assert actual_result.cost_estimate_usd == actual_record.estimated_cost_usd
    assert ledger.snapshot().reported_actual_cost_usd == 0.012

    # Unknown pricing: returns None (not 0.0) when fail_on_unknown_pricing=False, raises when True
    p_unk = _StubProvider(
        name="punk",
        model_name="unknown-model-x",
        usage=ModelUsage(input_tokens=100, output_tokens=50),
    )
    reg.register(p_unk, ProviderConfig(name=p_unk.name, default_model=p_unk.model_name))
    unknown_result = router.generate(
        ModelRequest(
            request_id="req-unk-1",
            messages=(ModelMessage(role="user", content="hi"),),
            provider="punk",
            model="unknown-model-x",
            max_output_tokens=50,
        )
    )
    unknown_record = ledger.usage_records()[-1]
    assert unknown_result.cost_status == "unknown"
    assert unknown_result.actual_cost_usd is None
    assert unknown_result.cost_estimate_usd is None
    assert unknown_record.actual_cost_usd is None
    assert unknown_record.estimated_cost_usd is None
    assert unknown_record.cost_status == "unknown"
    assert ledger.snapshot().unknown_cost_requests == 1

    strict_reg = ProviderRegistry()
    strict_reg.register(p_unk, ProviderConfig(name=p_unk.name, default_model=p_unk.model_name))
    strict_ledger = BudgetLedger(
        BudgetLimits(max_tokens=10_000, max_cost_usd=1.0, fail_on_unknown_pricing=True)
    )
    strict_router = ModelRouter(strict_reg, budget_ledger=strict_ledger, pricing_catalog=catalog)
    with pytest.raises(BudgetExceededError):
        strict_router.generate(
            ModelRequest(
                request_id="req-unk-2",
                messages=(ModelMessage(role="user", content="hi"),),
                provider="punk",
                model="unknown-model-x",
                max_output_tokens=50,
            )
        )

    # Provider failure releases reservation and does not charge
    p_fail = _StubProvider(
        name="pfail", model_name="claude-3-5-sonnet", usage=ModelUsage(100, 100), fail=True
    )
    reg.register(p_fail, ProviderConfig(name=p_fail.name, default_model=p_fail.model_name))
    before_tokens = ledger.snapshot().used_tokens
    with pytest.raises(RuntimeError):
        router.generate(
            ModelRequest(
                request_id="req-fail-1",
                messages=(ModelMessage(role="user", content="hi"),),
                provider="pfail",
                model="claude-3-5-sonnet",
                max_output_tokens=100,
            )
        )
    failure_snapshot = ledger.snapshot()
    assert failure_snapshot.used_tokens == before_tokens
    assert failure_snapshot.reserved_tokens == 0
    assert failure_snapshot.reserved_cost_usd == 0

    # Budget exhaustion raises BudgetExceededError
    tight_reg = ProviderRegistry()
    tight_reg.register(p1, ProviderConfig(name=p1.name, default_model=p1.model_name))
    tight_ledger = BudgetLedger(BudgetLimits(max_tokens=100, max_cost_usd=10.0))
    tight_router = ModelRouter(tight_reg, budget_ledger=tight_ledger, pricing_catalog=catalog)
    with pytest.raises(BudgetExceededError):
        tight_router.generate(
            ModelRequest(
                request_id="req-big",
                messages=(ModelMessage(role="user", content="hi"),),
                provider="p1",
                model="gpt-4o-mini",
                max_output_tokens=500,
            )
        )


# ---------------------------------------------------------------------------
# Priority 4 — ReasoningOrchestrationBridge Tool Schema Validation
# ---------------------------------------------------------------------------


class _TypedTool:
    spec = ToolSpec(
        name="typed_tool",
        description="Requires count:int and supports optional mode:str='fast'",
        input_schema={
            "type": "object",
            "properties": {
                "count": {"type": "integer"},
                "mode": {"type": "string", "default": "fast"},
            },
            "required": ["count"],
            "additionalProperties": False,
        },
    )

    def execute(self, arguments: dict[str, Any], ctx: Any) -> dict[str, Any]:
        return {"count": arguments["count"], "mode": arguments.get("mode")}


class _ForbiddenTool:
    spec = ToolSpec(
        name="forbidden_tool",
        description="Tool not granted to agent",
        input_schema={"type": "object", "properties": {}, "additionalProperties": False},
    )

    def execute(self, arguments: dict[str, Any], ctx: Any) -> dict[str, Any]:
        return {}


def test_p4_reasoning_bridge_schema_validation_and_no_echo_fallback(tmp_path: Path) -> None:
    c = build_container(Settings(db_path=tmp_path / "p4.db"), env={})
    try:
        c.registry.register(_TypedTool())
        c.registry.register(_ForbiddenTool())
        ag = c.agents.register(
            RegisterAgentRequest(name="r1", allowed_tools=("typed_tool", "echo"))
        )
        sess = c.sessions.activate(c.sessions.create(agent_id=ag.id).id)
        goal = c.goal_manager.create("Validate schemas", owner_agent_id=ag.id)

        # Valid args with schema-defined default applied
        p_ok = Plan(
            id="p_ok",
            goal_id=goal.id,
            strategy_id="t",
            revision=1,
            tasks=(TaskSpec(id="s1", description="run", action="typed_tool"),),
            batches=(("s1",),),
            estimated_seconds=1.0,
        )
        t_ok = c.reasoning_bridge.materialize_task(
            agent_id=ag.id,
            session_id=sess.id,
            goal=goal,
            plan=p_ok,
            arguments_by_step={"s1": {"count": 3}},
        )
        assert t_ok.input["steps"][0]["arguments"] == {"count": 3, "mode": "fast"}

        # Missing required field on echo raises PlanningError without a
        # {"message": spec.description} fallback.
        p_echo_empty = Plan(
            id="p_echo",
            goal_id=goal.id,
            strategy_id="t",
            revision=1,
            tasks=(TaskSpec(id="s1", description="hello", action="echo"),),
            batches=(("s1",),),
            estimated_seconds=1.0,
        )
        with pytest.raises(PlanningError):
            c.reasoning_bridge.materialize_task(
                agent_id=ag.id, session_id=sess.id, goal=goal, plan=p_echo_empty
            )

        # Invalid type -> PlanningError
        with pytest.raises(PlanningError):
            c.reasoning_bridge.materialize_task(
                agent_id=ag.id,
                session_id=sess.id,
                goal=goal,
                plan=p_ok,
                arguments_by_step={"s1": {"count": "not-an-int"}},
            )

        # Unknown tool -> PlanningError
        p_unk = Plan(
            id="p_unk",
            goal_id=goal.id,
            strategy_id="t",
            revision=1,
            tasks=(TaskSpec(id="s1", description="x", action="missing_tool"),),
            batches=(("s1",),),
            estimated_seconds=1.0,
        )
        with pytest.raises(PlanningError):
            c.reasoning_bridge.materialize_task(
                agent_id=ag.id, session_id=sess.id, goal=goal, plan=p_unk
            )

        # Unauthorized tool -> PermissionDeniedError
        p_unauth = Plan(
            id="p_unauth",
            goal_id=goal.id,
            strategy_id="t",
            revision=1,
            tasks=(TaskSpec(id="s1", description="x", action="forbidden_tool"),),
            batches=(("s1",),),
            estimated_seconds=1.0,
        )
        with pytest.raises(PermissionDeniedError):
            c.reasoning_bridge.materialize_task(
                agent_id=ag.id, session_id=sess.id, goal=goal, plan=p_unauth
            )
    finally:
        c.close()


# ---------------------------------------------------------------------------
# Priority 6 — Hybrid Memory Fallback, Embedding Mode, Consolidation Audit & Rollback
# ---------------------------------------------------------------------------


class _FailingEmbedder(EmbeddingProvider):
    is_neural_semantic = False

    def embed(self, text: str) -> list[float]:
        raise RuntimeError("embedder unavailable")


class _FakeNeuralEmbedder(EmbeddingProvider):
    is_neural_semantic = True

    def embed(self, text: str) -> list[float]:
        return [1.0, 0.0, 0.0, 0.0]


def test_p6_hybrid_memory_fallback_modes_dedup_and_rollback(tmp_path: Path) -> None:
    c = build_container(Settings(db_path=tmp_path / "p6.db"), env={})
    try:
        a1 = c.agents.register(RegisterAgentRequest(name="mem1"))
        a2 = c.agents.register(RegisterAgentRequest(name="mem2"))
        actor1 = MemoryActor.agent(a1.id)
        actor2 = MemoryActor.agent(a2.id)

        c.memories.remember(
            actor=actor1,
            agent_id=a1.id,
            content="alpha beta deploy window",
            scope=MemoryScope.AGENT,
        )
        c.memories.remember(
            actor=actor1,
            agent_id=a1.id,
            content="alpha beta deploy window",
            scope=MemoryScope.AGENT,
        )
        c.memories.remember(
            actor=actor2, agent_id=a2.id, content="alpha beta secret other", scope=MemoryScope.AGENT
        )

        # Failing embedder still falls back gracefully to lexical results & respects permissions
        failing_retriever = HybridMemoryRetriever(c.memories, embedding_provider=_FailingEmbedder())
        hits = failing_retriever.search(
            actor=actor1, agent_id=a1.id, query="deploy window", limit=5
        )
        assert len(hits) >= 1
        assert all(h.record.agent_id == a1.id for h in hits)
        assert len({h.record.id for h in hits}) == len(hits)

        # Neural embedder reports neural_semantic mode
        neural_retriever = HybridMemoryRetriever(
            c.memories, embedding_provider=_FakeNeuralEmbedder()
        )
        neural_hits = neural_retriever.search(actor=actor1, agent_id=a1.id, query="deploy", limit=5)
        assert neural_hits and neural_hits[0].embedding_mode == "neural_semantic"

        # Consolidation audit_history & rollback_last
        consolidator = MemoryConsolidator(c.memories)
        rep = consolidator.consolidate(actor=actor1, agent_id=a1.id)
        assert rep.duplicates_found >= 1
        assert len(consolidator.audit_history()) == 1
        restored = consolidator.rollback_last(actor=actor1)
        assert restored == len(rep.superseded_ids)
        assert len(consolidator.audit_history()) == 0
    finally:
        c.close()


# ---------------------------------------------------------------------------
# Priority 7 — Evidence-Based Execution Evaluation
# ---------------------------------------------------------------------------


def test_p7_evidence_based_system_evaluator_and_missing_answer_distinction() -> None:
    ev_tool = SystemEvaluator()

    # 1. Operational success without answer evidence -> quality_score is None
    rep_no_ans = ev_tool.evaluate_execution(
        ExecutionEvidence(
            task_id="t1",
            task_status="succeeded",
            tool_succeeded=2,
            tool_failed=0,
            answer_evidence_present=False,
        )
    )
    assert rep_no_ans.passed is True
    assert rep_no_ans.operational_health_score == 1.0
    assert rep_no_ans.quality_score is None
    assert rep_no_ans.quality_status == "unverified_missing_evidence"

    # 2. Failed tool / policy violation / partial workflow
    rep_fail = ev_tool.evaluate_execution(
        ExecutionEvidence(
            task_id="t2",
            task_status="failed",
            tool_succeeded=1,
            tool_failed=1,
            workflow_steps_total=4,
            workflow_steps_completed=2,
            workflow_steps_failed=1,
            policy_violations=1,
            answer_evidence_present=True,
            answer_evidence_score=0.4,
        ),
        criteria=ExecutionEvaluationCriteria(
            min_quality_score=0.7, disallow_policy_violations=True
        ),
    )
    assert rep_fail.passed is False
    assert rep_fail.operational_health_score < 0.8
    assert rep_fail.quality_score == 0.4
    assert rep_fail.quality_status == "failed"
    assert any("policy_violations" in f for f in rep_fail.findings)

    # 3. Reproducible evaluation
    rep_a = ev_tool.evaluate_execution(
        ExecutionEvidence(
            task_id="t3",
            task_status="succeeded",
            tool_succeeded=1,
            answer_evidence_present=True,
            answer_evidence_score=0.9,
        )
    )
    rep_b = ev_tool.evaluate_execution(
        ExecutionEvidence(
            task_id="t3",
            task_status="succeeded",
            tool_succeeded=1,
            answer_evidence_present=True,
            answer_evidence_score=0.9,
        )
    )
    assert rep_a.operational_health_score == rep_b.operational_health_score
    assert rep_a.quality_score == rep_b.quality_score
    assert rep_a.passed == rep_b.passed
