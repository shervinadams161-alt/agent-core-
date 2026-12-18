"""Every capacity reservation is released exactly once, including pre-execution failover.

A double release frees another attempt's slot, so the agent can run more work than its
capacity allows. These tests count reserve and release calls and require them to balance.
"""

from __future__ import annotations

from typing import Any

from agent_core.errors import NoCompatibleProviderError
from agent_core.multi_agent.contracts import DelegatedStep
from agent_core.multi_agent.supervisor import SupervisorAgent
from tests.unit.test_multi_agent_selection import _Recorder, _router, _supervisor


class _Spy:
    def __init__(self, sup: SupervisorAgent) -> None:
        self.reserved: list[str] = []
        self.released: list[str] = []
        registry = sup.registry
        real_reserve, real_release = registry.reserve_any, registry.release

        def reserve_any(agent_ids: Any, *, timeout: Any) -> Any:
            agent = real_reserve(agent_ids, timeout=timeout)
            if agent is not None:
                self.reserved.append(agent)
            return agent

        def release(agent_id: str) -> None:
            self.released.append(agent_id)
            real_release(agent_id)

        registry.reserve_any = reserve_any  # type: ignore[method-assign]
        registry.release = release  # type: ignore[method-assign]


def test_pre_execution_failover_releases_its_reservation_once(monkeypatch) -> None:
    def no_provider(*args: Any, **kwargs: Any) -> None:
        raise NoCompatibleProviderError("no provider for this policy")

    monkeypatch.setattr("agent_core.multi_agent.supervisor.route_step", no_provider)
    sup = _supervisor(_router())
    spy = _Spy(sup)
    step = DelegatedStep(
        step_id="s1",
        required_capability="draft",
        model_policy={"provider": "mock", "model": "mock-large"},
    )
    sup.coordinate([step], _Recorder())
    assert spy.reserved, "the failover path must have reserved a slot"
    assert sorted(spy.released) == sorted(spy.reserved)
    assert sup.registry.in_flight("writer") == 0
