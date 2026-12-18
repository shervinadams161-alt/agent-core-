"""Fencing of mission assignments: a worker whose lease has lapsed must not commit.

Regression for a confirmed defect: ``record_worker_result`` checked only that the assignment
was still ``open``. A worker whose lease had lapsed (but whose assignment had not yet been
swept to ``expired``) could still commit a result. The lease is the fence, so the commit
must be refused once it has lapsed.
"""

from __future__ import annotations

import pytest

from agent_core.agents.service import RegisterAgentRequest
from agent_core.bootstrap import Container
from agent_core.errors import ConflictError
from agent_core.multi_agent import DelegatedStep
from agent_core.multi_agent.requests import OPEN


def _lapsed_assignment(container: Container, clock: object, *, idempotent: bool) -> tuple[str, str]:
    agent = container.agents.register(
        RegisterAgentRequest(name="w-lapse", capabilities=["deploy"])
    ).id
    mid = container.missions.create(
        [DelegatedStep(step_id="s", required_capability="deploy", idempotent=idempotent)],
        trace_id="unit",
    )
    container.missions.run(mid)
    assignment = container.mission_requests.latest_assignment(mid, "s")
    assert assignment is not None and assignment["state"] == OPEN
    assert assignment["agent_id"] == agent
    # Advance past the lease, but do not run the sweep: the assignment is still 'open'.
    clock.advance(container.settings.mission_worker_lease_seconds + 5)  # type: ignore[attr-defined]
    return mid, agent


@pytest.mark.parametrize("idempotent", [True, False])
def test_result_after_lease_lapse_is_refused_before_sweep(
    clock_container: Container, manual_clock: object, idempotent: bool
) -> None:
    mid, agent = _lapsed_assignment(clock_container, manual_clock, idempotent=idempotent)
    with pytest.raises(ConflictError, match="lease"):
        clock_container.mission_requests.record_worker_result(
            mid,
            "s",
            agent,
            correlation_id="late-result-1",
            outcome="succeeded",
            output="done after lapse",
        )
    # Nothing was written: the assignment is still the open one, and the mission has no result.
    assert clock_container.mission_requests.latest_assignment(mid, "s")["state"] == OPEN  # type: ignore[index]
