"""Capability discovery, health tracking, and capacity reservation for multi-agent coordination.

Selection is deterministic and explainable.  Candidates are ordered by a
documented tuple (see :data:`SELECTION_ORDER`) rather than an opaque score, and
every candidate carries the human-readable reasons that produced its position.

Capacity is *reserved*, not merely read: :meth:`CapabilityRegistry.reserve_any`
atomically claims a slot so concurrent delegations cannot exceed
``AgentProfile.max_concurrent``.  Health is recomputed from the registry's own
failure history on every read, so a runtime-level failure is not erased by the
next service synchronisation.
"""

from __future__ import annotations

import threading
import time
from collections.abc import Callable, Sequence
from dataclasses import dataclass, field, replace
from typing import Any

from ..errors import NotFoundError
from .contracts import AgentHealth, AgentProfile, AgentRole

#: Ordering used by :meth:`CapabilityRegistry.select`, most significant first.
SELECTION_ORDER: tuple[str, ...] = (
    "health (healthy before degraded)",
    "capacity (free slot before saturated)",
    "recent failure rate (lower first)",
    "observed mean latency (faster first; unknown last)",
    "current utilisation (lower first)",
    "agent_id (lexical tie-break, deterministic)",
)


@dataclass(slots=True)
class _Entry:
    profile: AgentProfile
    #: Capabilities declared by a manual ``register`` call; preserved across syncs.
    manual_caps: frozenset[str] = frozenset()
    from_service: bool = False
    service_unhealthy: bool = False
    service_busy: bool = False
    consecutive_failures: int = 0
    unhealthy_until: float | None = None
    successes: int = 0
    failures: int = 0
    latency_ewma: float | None = None
    in_flight: int = 0
    #: Verifier outcomes for this agent's attempts (historical quality evidence).
    verified_passes: int = 0
    verifications: int = 0


@dataclass(frozen=True, slots=True)
class SelectionCandidate:
    """One eligible agent with the reasons for its rank."""

    profile: AgentProfile
    rank: int
    free_slots: int
    failure_rate: float
    mean_latency: float | None
    reasons: tuple[str, ...] = field(default_factory=tuple)
    #: Verifier outcomes behind this agent's historical quality (selection scores them).
    verified_passes: int = 0
    verifications: int = 0


def _service_metadata(ag: Any) -> dict[str, Any]:
    """Profile metadata derived from an AgentService record (no prompts, no credentials)."""
    return {
        "name": ag.name,
        "status": ag.status.value,
        # Operator-set model preference. Per-step routing reads it; it is not a grant.
        "preferred_provider": getattr(ag, "preferred_provider", None),
        "preferred_model": getattr(ag, "preferred_model", None),
    }


class CapabilityRegistry:
    """Thread-safe registry for agent discovery, health, and capacity."""

    def __init__(
        self,
        *,
        clock: Callable[[], float] = time.monotonic,
        cooldown_seconds: float = 30.0,
        unhealthy_threshold: int = 3,
        latency_alpha: float = 0.3,
    ) -> None:
        if cooldown_seconds < 0:
            raise ValueError("cooldown_seconds must be >= 0")
        if unhealthy_threshold < 1:
            raise ValueError("unhealthy_threshold must be >= 1")
        if not 0 < latency_alpha <= 1:
            raise ValueError("latency_alpha must be in (0, 1]")
        self._lock = threading.RLock()
        self._capacity_changed = threading.Condition(self._lock)
        self._entries: dict[str, _Entry] = {}
        self._clock = clock
        self._cooldown = cooldown_seconds
        self._threshold = unhealthy_threshold
        self._alpha = latency_alpha

    # ------------------------------------------------------------------ profiles
    def register(self, profile: AgentProfile) -> AgentProfile:
        """Register or replace a profile.  Manual registration takes precedence over sync."""
        with self._lock:
            entry = self._entries.get(profile.agent_id)
            if entry is None:
                self._entries[profile.agent_id] = _Entry(
                    profile=profile, manual_caps=profile.capabilities
                )
            else:
                entry.profile = profile
                entry.manual_caps = profile.capabilities
                entry.from_service = False
            self._capacity_changed.notify_all()
            return profile

    def get(self, agent_id: str) -> AgentProfile:
        with self._lock:
            entry = self._entries.get(agent_id)
            if entry is None:
                raise NotFoundError(f"Agent profile {agent_id!r} not registered")
            return self._with_health(entry)

    def discover(
        self,
        *,
        required_capability: str | None = None,
        role: AgentRole | None = None,
        include_degraded: bool = True,
    ) -> list[AgentProfile]:
        """Healthy-first discovery filtered by capability and role (no capacity check)."""
        with self._lock:
            matches: list[AgentProfile] = []
            for entry in self._entries.values():
                profile = self._with_health(entry)
                if profile.health == AgentHealth.UNHEALTHY:
                    continue
                if not include_degraded and profile.health == AgentHealth.DEGRADED:
                    continue
                if role is not None and profile.role != role:
                    continue
                if (
                    required_capability is not None
                    and required_capability not in profile.capabilities
                ):
                    continue
                matches.append(profile)
            matches.sort(
                key=lambda p: (
                    0 if p.health == AgentHealth.HEALTHY else 1,
                    self._entries[p.agent_id].failures,
                    p.agent_id,
                )
            )
            return matches

    # ----------------------------------------------------------------- selection
    def select(
        self,
        *,
        capability: str,
        tool: str | None = None,
        role: AgentRole | None = None,
        exclude: Sequence[str] = (),
    ) -> list[SelectionCandidate]:
        """Eligible agents for a step, ordered by :data:`SELECTION_ORDER`.

        Saturated agents are returned (with ``free_slots == 0``) so callers can wait
        for capacity instead of mis-reporting "no agent".  Unhealthy agents never appear.
        """
        excluded = set(exclude)
        with self._lock:
            scored: list[tuple[tuple[Any, ...], SelectionCandidate]] = []
            for entry in self._entries.values():
                profile = self._with_health(entry)
                if profile.agent_id in excluded or profile.health == AgentHealth.UNHEALTHY:
                    continue
                if capability not in profile.capabilities:
                    continue
                if tool is not None and tool not in profile.capabilities:
                    continue
                if role is not None and profile.role != role:
                    continue
                free = max(0, profile.max_concurrent - entry.in_flight)
                attempts = entry.successes + entry.failures
                failure_rate = (entry.failures / attempts) if attempts else 0.0
                latency = entry.latency_ewma
                key = (
                    0 if profile.health == AgentHealth.HEALTHY else 1,
                    0 if free > 0 else 1,
                    round(failure_rate, 6),
                    (1, 0.0) if latency is None else (0, round(latency, 6)),
                    round(entry.in_flight / profile.max_concurrent, 6),
                    profile.agent_id,
                )
                reasons = [
                    f"health={profile.health.value}",
                    f"free_slots={free}/{profile.max_concurrent}",
                    f"failure_rate={failure_rate:.2f} over {attempts} attempts",
                ]
                reasons.append("latency=unknown" if latency is None else f"latency={latency:.3f}s")
                scored.append(
                    (
                        key,
                        SelectionCandidate(
                            profile=profile,
                            rank=0,
                            free_slots=free,
                            failure_rate=failure_rate,
                            mean_latency=latency,
                            reasons=tuple(reasons),
                            verified_passes=entry.verified_passes,
                            verifications=entry.verifications,
                        ),
                    )
                )
            scored.sort(key=lambda item: item[0])
            return [
                replace(candidate, rank=index) for index, (_, candidate) in enumerate(scored, 1)
            ]

    def inventory(
        self,
        *,
        capability: str,
        tool: str | None = None,
        role: AgentRole | None = None,
    ) -> list[tuple[str, str | None]]:
        """Every registered agent with the reason it is ineligible (``None`` = eligible).

        Unlike :meth:`select`, this does not drop ineligible agents. It is the evidence behind
        an exclusion, so an operator can see why an agent was not chosen.
        """
        with self._lock:
            rows: list[tuple[str, str | None]] = []
            for agent_id in sorted(self._entries):
                entry = self._entries[agent_id]
                profile = self._with_health(entry)
                reason: str | None = None
                if capability not in profile.capabilities:
                    reason = "capability_not_granted"
                elif tool is not None and tool not in profile.capabilities:
                    reason = "tool_not_granted"
                elif role is not None and profile.role != role:
                    reason = "role_mismatch"
                elif profile.health == AgentHealth.UNHEALTHY:
                    reason = "unhealthy"
                rows.append((agent_id, reason))
            return rows

    # ------------------------------------------------------------------ capacity
    def reserve_any(self, agent_ids: Sequence[str], *, timeout: float | None) -> str | None:
        """Atomically reserve one slot on the first agent (in order) with spare capacity.

        Blocks up to ``timeout`` seconds (``None`` = no wait, ``0`` = try once).  Returns
        the reserved agent id, or ``None`` if no slot became available or every
        candidate became unhealthy/unknown.  Every successful call must be paired with
        :meth:`release`.
        """
        wait_until = None if timeout is None else time.monotonic() + max(0.0, timeout)
        with self._capacity_changed:
            while True:
                any_live = False
                for agent_id in agent_ids:
                    entry = self._entries.get(agent_id)
                    if entry is None:
                        continue
                    profile = self._with_health(entry)
                    if profile.health == AgentHealth.UNHEALTHY:
                        continue
                    any_live = True
                    if entry.in_flight < profile.max_concurrent:
                        entry.in_flight += 1
                        return agent_id
                if not any_live or wait_until is None:
                    return None
                remaining = wait_until - time.monotonic()
                if remaining <= 0:
                    return None
                self._capacity_changed.wait(timeout=remaining)

    def release(self, agent_id: str) -> None:
        with self._capacity_changed:
            entry = self._entries.get(agent_id)
            if entry is not None and entry.in_flight > 0:
                entry.in_flight -= 1
            self._capacity_changed.notify_all()

    def in_flight(self, agent_id: str) -> int:
        with self._lock:
            entry = self._entries.get(agent_id)
            return 0 if entry is None else entry.in_flight

    # -------------------------------------------------------------------- health
    def record_verification(self, agent_id: str, *, passed: bool) -> None:
        """Record one verifier outcome. Feeds the historical quality used by selection."""
        with self._lock:
            entry = self._entries.get(agent_id)
            if entry is None:
                return
            entry.verifications += 1
            if passed:
                entry.verified_passes += 1

    def record_success(self, agent_id: str, *, latency_seconds: float | None = None) -> None:
        with self._capacity_changed:
            entry = self._entries.get(agent_id)
            if entry is None:
                return
            entry.successes += 1
            entry.consecutive_failures = 0
            entry.unhealthy_until = None
            if latency_seconds is not None and latency_seconds >= 0:
                if entry.latency_ewma is None:
                    entry.latency_ewma = latency_seconds
                else:
                    entry.latency_ewma = (
                        self._alpha * latency_seconds + (1 - self._alpha) * entry.latency_ewma
                    )
            self._capacity_changed.notify_all()

    def record_failure(
        self, agent_id: str, *, unhealthy_threshold: int | None = None
    ) -> AgentHealth:
        """Record an attributable worker failure.  Opens a cooldown after the threshold.

        After the cooldown the agent is probed again as ``DEGRADED`` (half-open) until
        it succeeds.
        """
        threshold = self._threshold if unhealthy_threshold is None else unhealthy_threshold
        with self._capacity_changed:
            entry = self._entries.get(agent_id)
            if entry is None:
                return AgentHealth.UNHEALTHY
            entry.failures += 1
            entry.consecutive_failures += 1
            if entry.consecutive_failures >= threshold:
                entry.unhealthy_until = self._clock() + self._cooldown
            self._capacity_changed.notify_all()
            return self._with_health(entry).health

    # ---------------------------------------------------------------- service sync
    def sync_from_agent_service(
        self, agent_service: object, *, service_max_concurrent: int = 1
    ) -> list[AgentProfile]:
        """Discover registered agents from AgentService and merge them into the registry.

        Merge rules (so repeated syncs do not erase learned state):

        * Service-derived capabilities are unioned with any existing capabilities.
        * A manually registered profile keeps its role and ``max_concurrent``.
        * Health is *not* reset: archived/suspended/failed service status forces
          ``UNHEALTHY``; ``busy`` forces ``DEGRADED``; otherwise local failure history
          decides.
        """
        from ..models import AgentStatus

        agents = agent_service.list(limit=200)  # type: ignore[attr-defined]
        synced: list[AgentProfile] = []
        with self._capacity_changed:
            for ag in agents:
                # AgentService is the source of truth for service-granted capabilities:
                # a revoked tool disappears here.  Manual capabilities are kept.
                service_caps = frozenset(ag.capabilities) | frozenset(ag.allowed_tools)
                entry = self._entries.get(ag.id)
                if entry is None:
                    profile = AgentProfile(
                        agent_id=ag.id,
                        role=AgentRole.EXECUTOR,
                        capabilities=service_caps,
                        max_concurrent=service_max_concurrent,
                        metadata=_service_metadata(ag),
                    )
                    entry = _Entry(profile=profile, from_service=True)
                    self._entries[ag.id] = entry
                else:
                    manual = not entry.from_service
                    base = entry.profile
                    entry.profile = AgentProfile(
                        agent_id=ag.id,
                        role=base.role if manual else AgentRole.EXECUTOR,
                        capabilities=service_caps | entry.manual_caps,
                        max_concurrent=base.max_concurrent if manual else service_max_concurrent,
                        health=base.health,
                        metadata=_service_metadata(ag),
                    )
                entry.service_unhealthy = ag.status in (
                    AgentStatus.ARCHIVED,
                    AgentStatus.SUSPENDED,
                    AgentStatus.FAILED,
                )
                entry.service_busy = ag.status == AgentStatus.BUSY
                synced.append(self._with_health(entry))
            self._capacity_changed.notify_all()
        return synced

    # ----------------------------------------------------------------- inspection
    def snapshot(self) -> list[dict[str, Any]]:
        """Non-sensitive roster for observability: no prompts, memory, or credentials."""
        with self._lock:
            rows: list[dict[str, Any]] = []
            for agent_id in sorted(self._entries):
                entry = self._entries[agent_id]
                profile = self._with_health(entry)
                rows.append(
                    {
                        "agent_id": agent_id,
                        "role": profile.role.value,
                        "health": profile.health.value,
                        "capabilities": sorted(profile.capabilities),
                        "max_concurrent": profile.max_concurrent,
                        "in_flight": entry.in_flight,
                        "successes": entry.successes,
                        "failures": entry.failures,
                        "mean_latency_seconds": entry.latency_ewma,
                    }
                )
            return rows

    # -------------------------------------------------------------------- helpers
    def _with_health(self, entry: _Entry) -> AgentProfile:
        """Effective profile: derived health, never stored state."""
        now = self._clock()
        if (
            entry.service_unhealthy
            or (entry.unhealthy_until is not None and now < entry.unhealthy_until)
            or entry.profile.health == AgentHealth.UNHEALTHY
        ):
            health = AgentHealth.UNHEALTHY
        elif (
            entry.service_busy
            or entry.consecutive_failures > 0
            or entry.profile.health == AgentHealth.DEGRADED
        ):
            health = AgentHealth.DEGRADED
        else:
            health = AgentHealth.HEALTHY
        if health == entry.profile.health:
            return entry.profile
        return replace(entry.profile, health=health)
