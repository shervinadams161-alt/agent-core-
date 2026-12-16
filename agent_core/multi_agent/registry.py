"""Capability discovery and health-aware registry for multi-agent coordination."""

from __future__ import annotations

import threading
from dataclasses import replace

from ..errors import NotFoundError
from .contracts import AgentHealth, AgentProfile, AgentRole


class CapabilityRegistry:
    """Thread-safe registry for agent capability discovery and health tracking."""

    def __init__(self) -> None:
        self._lock = threading.RLock()
        self._profiles: dict[str, AgentProfile] = {}
        self._failures: dict[str, int] = {}

    def register(self, profile: AgentProfile) -> AgentProfile:
        with self._lock:
            self._profiles[profile.agent_id] = profile
            self._failures.setdefault(profile.agent_id, 0)
            return profile

    def get(self, agent_id: str) -> AgentProfile:
        with self._lock:
            if agent_id not in self._profiles:
                raise NotFoundError(f"Agent profile {agent_id!r} not registered")
            return self._profiles[agent_id]

    def discover(
        self,
        *,
        required_capability: str | None = None,
        role: AgentRole | None = None,
        include_degraded: bool = True,
    ) -> list[AgentProfile]:
        with self._lock:
            matches: list[AgentProfile] = []
            for p in self._profiles.values():
                if p.health == AgentHealth.UNHEALTHY:
                    continue
                if not include_degraded and p.health == AgentHealth.DEGRADED:
                    continue
                if role is not None and p.role != role:
                    continue
                if required_capability is not None and required_capability not in p.capabilities:
                    continue
                matches.append(p)
            # Healthy first, then lowest failure count, then agent_id
            matches.sort(
                key=lambda p: (
                    0 if p.health == AgentHealth.HEALTHY else 1,
                    self._failures.get(p.agent_id, 0),
                    p.agent_id,
                )
            )
            return matches

    def record_success(self, agent_id: str) -> None:
        with self._lock:
            if agent_id in self._profiles:
                self._failures[agent_id] = 0
                if self._profiles[agent_id].health != AgentHealth.HEALTHY:
                    self._profiles[agent_id] = replace(
                        self._profiles[agent_id], health=AgentHealth.HEALTHY
                    )

    def record_failure(self, agent_id: str, *, unhealthy_threshold: int = 3) -> AgentHealth:
        with self._lock:
            if agent_id not in self._profiles:
                return AgentHealth.UNHEALTHY
            count = self._failures.get(agent_id, 0) + 1
            self._failures[agent_id] = count
            new_health = (
                AgentHealth.UNHEALTHY if count >= unhealthy_threshold else AgentHealth.DEGRADED
            )
            self._profiles[agent_id] = replace(self._profiles[agent_id], health=new_health)
            return new_health

    def sync_from_agent_service(self, agent_service: object) -> list[AgentProfile]:
        """Discover registered agents and register their capabilities from AgentService."""
        from ..models import AgentStatus

        agents = agent_service.list(limit=200)  # type: ignore[attr-defined]
        synced: list[AgentProfile] = []
        for ag in agents:
            if ag.status in (AgentStatus.ARCHIVED, AgentStatus.SUSPENDED, AgentStatus.FAILED):
                health = AgentHealth.UNHEALTHY
            elif ag.status == AgentStatus.BUSY:
                health = AgentHealth.DEGRADED
            else:
                health = AgentHealth.HEALTHY
            caps = frozenset(ag.capabilities) | frozenset(ag.allowed_tools)
            profile = AgentProfile(
                agent_id=ag.id,
                role=AgentRole.EXECUTOR,
                capabilities=caps,
                max_concurrent=1,
                health=health,
                metadata={"name": ag.name, "status": ag.status.value},
            )
            self.register(profile)
            synced.append(profile)
        return synced
