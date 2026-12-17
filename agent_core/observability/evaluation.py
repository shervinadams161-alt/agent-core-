"""Behavioral and evidence-based execution evaluation and regression detection."""

from __future__ import annotations

import threading
import time
from collections.abc import Callable, Mapping, Sequence
from dataclasses import dataclass, field
from typing import Any


@dataclass(frozen=True, slots=True)
class EvaluationCase:
    case_id: str
    description: str
    run: Callable[[], Any]
    validator: Callable[[Any], bool]


@dataclass(frozen=True, slots=True)
class BehavioralEvalResult:
    case_id: str
    passed: bool
    latency_ms: float
    error: str | None = None


@dataclass(frozen=True, slots=True)
class EvaluationSuiteReport:
    total: int
    passed: int
    failed: int
    pass_rate: float
    avg_latency_ms: float
    results: tuple[BehavioralEvalResult, ...]


@dataclass(frozen=True, slots=True)
class RegressionReport:
    regressed: bool
    pass_rate_delta: float
    latency_ratio: float
    reasons: tuple[str, ...]


@dataclass(frozen=True, slots=True)
class ExecutionEvidence:
    """Sanitized operational and outcome evidence from a real execution (no prompts/secrets)."""

    task_id: str
    task_status: str
    tool_succeeded: int = 0
    tool_failed: int = 0
    reasoning_plan_completed: bool | None = None
    workflow_steps_total: int = 0
    workflow_steps_completed: int = 0
    workflow_steps_failed: int = 0
    workflow_uncertain: bool = False
    retries: int = 0
    provider_success_rate: float | None = None
    latency_ms: float | None = None
    tokens_used: int = 0
    cost_usd: float | None = None
    memory_retrieval_mode: str | None = None
    policy_violations: int = 0
    answer_evidence_present: bool = False
    answer_evidence_score: float | None = None


@dataclass(frozen=True, slots=True)
class ExecutionEvaluationCriteria:
    name: str = "default"
    max_latency_ms: float | None = None
    max_retries: int | None = None
    disallow_policy_violations: bool = True
    require_answer_evidence: bool = False
    min_quality_score: float = 0.7


@dataclass(frozen=True, slots=True)
class ExecutionQualityReport:
    task_id: str
    operational_health_score: float
    quality_score: float | None
    quality_status: str  # "verified" | "unverified_missing_evidence" | "failed"
    passed: bool
    findings: tuple[str, ...]
    provenance: Mapping[str, Any] = field(default_factory=dict)

    def to_dict(self) -> dict[str, Any]:
        return {
            "task_id": self.task_id,
            "operational_health_score": self.operational_health_score,
            "quality_score": self.quality_score,
            "quality_status": self.quality_status,
            "passed": self.passed,
            "findings": list(self.findings),
            "provenance": dict(self.provenance),
        }


class SystemEvaluator:
    """Evaluates runtime behavior and completed executions from verified evidence."""

    def __init__(self) -> None:
        self._lock = threading.RLock()
        self._history: list[ExecutionQualityReport] = []

    def evaluate(self, cases: Sequence[EvaluationCase]) -> EvaluationSuiteReport:
        results: list[BehavioralEvalResult] = []
        for case in cases:
            t0 = time.perf_counter()
            try:
                out = case.run()
                ok = bool(case.validator(out))
                dur = round((time.perf_counter() - t0) * 1000, 3)
                results.append(
                    BehavioralEvalResult(case_id=case.case_id, passed=ok, latency_ms=dur)
                )
            except Exception as exc:
                dur = round((time.perf_counter() - t0) * 1000, 3)
                results.append(
                    BehavioralEvalResult(
                        case_id=case.case_id,
                        passed=False,
                        latency_ms=dur,
                        error=str(exc) or type(exc).__name__,
                    )
                )
        total = len(results)
        passed = sum(1 for r in results if r.passed)
        failed = total - passed
        pass_rate = round(passed / total, 4) if total else 0.0
        avg_lat = round(sum(r.latency_ms for r in results) / total, 3) if total else 0.0
        return EvaluationSuiteReport(
            total=total,
            passed=passed,
            failed=failed,
            pass_rate=pass_rate,
            avg_latency_ms=avg_lat,
            results=tuple(results),
        )

    def evaluate_execution(
        self,
        evidence: ExecutionEvidence,
        *,
        criteria: ExecutionEvaluationCriteria | None = None,
    ) -> ExecutionQualityReport:
        crit = criteria or ExecutionEvaluationCriteria()
        findings: list[str] = []
        health_score = 1.0

        if evidence.task_status != "succeeded":
            health_score -= 0.5
            findings.append(f"task_status_not_succeeded:{evidence.task_status}")

        if evidence.tool_failed > 0:
            total_tools = evidence.tool_succeeded + evidence.tool_failed
            fail_ratio = evidence.tool_failed / max(1, total_tools)
            health_score -= min(0.4, 0.4 * fail_ratio)
            findings.append(f"tool_failures:{evidence.tool_failed}")

        if evidence.reasoning_plan_completed is False:
            health_score -= 0.25
            findings.append("reasoning_plan_incomplete")

        if evidence.workflow_steps_failed > 0 or evidence.workflow_uncertain:
            health_score -= 0.3
            findings.append("workflow_incomplete_or_uncertain")

        if evidence.policy_violations > 0:
            if crit.disallow_policy_violations:
                health_score -= 0.4
            findings.append(f"policy_violations:{evidence.policy_violations}")

        if crit.max_retries is not None and evidence.retries > crit.max_retries:
            health_score -= 0.15
            findings.append(f"retries_exceeded:{evidence.retries}>{crit.max_retries}")

        if (
            crit.max_latency_ms is not None
            and evidence.latency_ms is not None
            and evidence.latency_ms > crit.max_latency_ms
        ):
            health_score -= 0.15
            findings.append(f"latency_exceeded:{evidence.latency_ms:.1f}ms")

        if evidence.provider_success_rate is not None and evidence.provider_success_rate < 1.0:
            health_score -= min(0.2, (1.0 - evidence.provider_success_rate) * 0.2)

        health_score = round(max(0.0, min(1.0, health_score)), 4)

        # Strictly separate operational health from answer quality: never fabricate quality_score!
        quality_score: float | None = None
        if evidence.answer_evidence_present and evidence.answer_evidence_score is not None:
            quality_score = round(max(0.0, min(1.0, float(evidence.answer_evidence_score))), 4)
            if quality_score < crit.min_quality_score:
                quality_status = "failed"
                findings.append(f"quality_below_threshold:{quality_score}<{crit.min_quality_score}")
            else:
                quality_status = "verified"
        else:
            quality_status = "unverified_missing_evidence"
            if crit.require_answer_evidence:
                findings.append("missing_answer_evidence")

        op_ok = (
            evidence.task_status == "succeeded"
            and evidence.tool_failed == 0
            and not evidence.workflow_uncertain
            and evidence.workflow_steps_failed == 0
            and (not crit.disallow_policy_violations or evidence.policy_violations == 0)
            and (crit.max_retries is None or evidence.retries <= crit.max_retries)
            and (
                crit.max_latency_ms is None
                or evidence.latency_ms is None
                or evidence.latency_ms <= crit.max_latency_ms
            )
        )
        qual_ok = (
            (quality_status == "verified")
            if crit.require_answer_evidence
            else (quality_status != "failed")
        )
        passed = bool(op_ok and qual_ok)

        provenance = {
            "criteria": crit.name,
            "evidence_sources": [
                s
                for s, present in (
                    ("task_service", True),
                    ("tool_steps", (evidence.tool_succeeded + evidence.tool_failed) > 0),
                    ("reasoning", evidence.reasoning_plan_completed is not None),
                    ("workflow", evidence.workflow_steps_total > 0),
                    ("answer_evidence", evidence.answer_evidence_present),
                )
                if present
            ],
            "memory_retrieval_mode": evidence.memory_retrieval_mode,
        }
        report = ExecutionQualityReport(
            task_id=evidence.task_id,
            operational_health_score=health_score,
            quality_score=quality_score,
            quality_status=quality_status,
            passed=passed,
            findings=tuple(findings),
            provenance=provenance,
        )
        with self._lock:
            self._history.append(report)
        return report

    def evaluate_task_from_container(
        self,
        container: Any,
        task_id: str,
        *,
        criteria: ExecutionEvaluationCriteria | None = None,
        answer_evidence_score: float | None = None,
    ) -> ExecutionQualityReport:
        task = container.tasks.get(task_id)
        steps = container.steps.list(task_id) if container.steps is not None else []
        tool_ok = sum(1 for s in steps if s.status.value in ("succeeded", "idempotent_hit"))
        tool_fail = sum(1 for s in steps if s.status.value in ("failed", "timed_out"))
        approvals = container.approvals.list(task_id=task_id)
        policy_violations = sum(1 for a in approvals if a.status.value == "rejected")
        goal_completed: bool | None = None
        if (
            isinstance(task.metadata, dict)
            and "goal_id" in task.metadata
            and container.goal_manager is not None
        ):
            try:
                g = container.goal_manager.get(task.metadata["goal_id"])
                goal_completed = g.status.value == "completed"
            except Exception:
                goal_completed = None
        wf_total = 0
        wf_ok = 0
        wf_fail = 0
        wf_unc = False
        if (
            isinstance(task.metadata, dict)
            and "workflow_id" in task.metadata
            and container.workflow_store is not None
        ):
            loaded = container.workflow_store.load(task.metadata["workflow_id"])
            if loaded is not None:
                recs = loaded.get("records", {})
                wf_total = len(recs)
                wf_ok = sum(
                    1
                    for r in recs.values()
                    if r.status in ("succeeded", "idempotent_hit", "checkpointed")
                )
                wf_fail = sum(
                    1 for r in recs.values() if r.status in ("failed", "timed_out", "uncertain")
                )
                wf_unc = any(getattr(r, "execution_uncertain", False) for r in recs.values())
        ev = ExecutionEvidence(
            task_id=task.id,
            task_status=task.status.value,
            tool_succeeded=tool_ok,
            tool_failed=tool_fail,
            reasoning_plan_completed=goal_completed,
            workflow_steps_total=wf_total,
            workflow_steps_completed=wf_ok,
            workflow_steps_failed=wf_fail,
            workflow_uncertain=wf_unc,
            retries=max(0, task.attempt - 1),
            policy_violations=policy_violations,
            answer_evidence_present=(answer_evidence_score is not None),
            answer_evidence_score=answer_evidence_score,
        )
        return self.evaluate_execution(ev, criteria=criteria)

    def history(self) -> tuple[ExecutionQualityReport, ...]:
        with self._lock:
            return tuple(self._history)


class RegressionDetector:
    """Detects pass-rate drops or latency regressions against a baseline report."""

    def __init__(self, *, max_latency_ratio: float = 2.0, max_pass_rate_drop: float = 0.0) -> None:
        self._max_lat_ratio = max_latency_ratio
        self._max_drop = max_pass_rate_drop

    def compare(
        self, baseline: EvaluationSuiteReport, current: EvaluationSuiteReport
    ) -> RegressionReport:
        reasons: list[str] = []
        delta = round(current.pass_rate - baseline.pass_rate, 4)
        if delta < -self._max_drop:
            reasons.append(f"Pass rate dropped by {abs(delta):.4f}")
        lat_ratio = (
            round(current.avg_latency_ms / baseline.avg_latency_ms, 3)
            if baseline.avg_latency_ms > 0
            else 1.0
        )
        if lat_ratio > self._max_lat_ratio:
            reasons.append(f"Average latency increased {lat_ratio}x (> {self._max_lat_ratio}x)")
        return RegressionReport(
            regressed=bool(reasons),
            pass_rate_delta=delta,
            latency_ratio=lat_ratio,
            reasons=tuple(reasons),
        )
