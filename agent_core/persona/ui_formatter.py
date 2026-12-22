"""Role hierarchy view and deterministic persona-voiced UI step formatter."""

from __future__ import annotations

from collections.abc import Callable, Mapping, Sequence
from dataclasses import dataclass
from types import MappingProxyType
from typing import Any

from .core import CorePersona

DEFAULT_UI_TEMPLATES: Mapping[str, str] = MappingProxyType(
    {
        "started": "{commander} has started '{goal}'.",
        "delegated": "{commander} assigned {role_label} ({agent_name}) to handle '{detail}'.",
        "researching": "{role_label} is gathering details on '{detail}'.",
        "coding": "{role_label} is implementing '{detail}'.",
        "reviewing": "{role_label} is reviewing '{detail}'.",
        "waiting_clarification": "{commander} needs clarification before continuing: {detail}",
        "retrying": "{commander} is retrying '{detail}' (attempt {attempt}).",
        "completed": "{commander} finished '{goal}'.",
        "failed": "{commander} hit a blocker on '{detail}': {error}",
    }
)

LIFECYCLE_STAGES: frozenset[str] = frozenset(DEFAULT_UI_TEMPLATES.keys())

PolishFn = Callable[[str, str, Mapping[str, Any]], str]


class _SafeFormatDict(dict[str, Any]):
    """Prevents KeyError when optional template placeholders are omitted."""

    def __missing__(self, key: str) -> str:
        return "{" + key + "}"


@dataclass(frozen=True, slots=True)
class HierarchyMember:
    role: str
    display_label: str
    agent_id: str | None = None
    agent_name: str | None = None
    is_commander: bool = False

    def to_dict(self) -> dict[str, Any]:
        return {
            "role": self.role,
            "display_label": self.display_label,
            "agent_id": self.agent_id,
            "agent_name": self.agent_name,
            "is_commander": self.is_commander,
        }


@dataclass(frozen=True, slots=True)
class AgentHierarchyView:
    """Commander + sub-agent hierarchy themed with the active CorePersona."""

    commander: HierarchyMember
    sub_agents: tuple[HierarchyMember, ...]

    @classmethod
    def from_persona(
        cls,
        persona: CorePersona,
        *,
        commander_id: str | None = None,
        delegates: Sequence[Mapping[str, Any]] = (),
    ) -> AgentHierarchyView:
        commander_label = persona.role_label("commander")
        commander = HierarchyMember(
            role="commander",
            display_label=f"{persona.display_name} ({commander_label})",
            agent_id=commander_id,
            agent_name=persona.display_name,
            is_commander=True,
        )
        members: list[HierarchyMember] = []
        for entry in delegates:
            role = str(entry.get("role") or "worker").strip().lower()
            label = persona.role_label(role)
            agent_name = str(entry.get("agent_name") or label).strip()
            members.append(
                HierarchyMember(
                    role=role,
                    display_label=label,
                    agent_id=str(entry["agent_id"]) if entry.get("agent_id") is not None else None,
                    agent_name=agent_name,
                    is_commander=False,
                )
            )
        return cls(commander=commander, sub_agents=tuple(members))

    def label_for(self, role: str) -> str:
        key = (role or "").strip().lower()
        if key in ("commander", "orchestrator"):
            return self.commander.display_label
        for member in self.sub_agents:
            if member.role == key:
                return member.display_label
        return key.replace("_", " ").title() if key else self.commander.display_label

    def to_dict(self) -> dict[str, Any]:
        return {
            "commander": self.commander.to_dict(),
            "sub_agents": [m.to_dict() for m in self.sub_agents],
        }


class PersonaUIFormatter:
    """Formats structured runtime/mission step events into persona-voiced UI lines.

    Uses fast deterministic templates by default. An optional ``polish_fn`` hook
    allows a lightweight Flash model to rewrite lines without changing callers.
    """

    def __init__(
        self,
        persona: CorePersona,
        *,
        polish_fn: PolishFn | None = None,
    ) -> None:
        self._persona = persona
        self._polish_fn = polish_fn
        merged = dict(DEFAULT_UI_TEMPLATES)
        for key, tmpl in persona.ui_templates.items():
            if tmpl:
                merged[key] = tmpl
        self._templates: Mapping[str, str] = MappingProxyType(merged)

    @property
    def persona(self) -> CorePersona:
        return self._persona

    def format_step(
        self,
        stage: str,
        *,
        role: str = "commander",
        agent_name: str | None = None,
        goal: str | None = None,
        detail: str | None = None,
        error: str | None = None,
        attempt: int | None = None,
        extra: Mapping[str, Any] | None = None,
        use_polish: bool = True,
    ) -> str:
        stage_key = (stage or "").strip().lower()
        template = self._templates.get(
            stage_key,
            "{commander} [{stage}] {role_label}: {detail}",
        )
        role_label = self._persona.role_label(role)
        safe_goal = (goal or detail or "current task").strip()
        safe_detail = (detail or goal or stage_key or "step").strip()
        context: dict[str, Any] = {
            "stage": stage_key or "update",
            "commander": self._persona.display_name,
            "role": role,
            "role_label": role_label,
            "agent_name": (agent_name or role_label).strip(),
            "goal": safe_goal,
            "detail": safe_detail,
            "error": (error or "unknown error").strip(),
            "attempt": attempt if attempt is not None else 1,
        }
        if extra:
            for k, v in extra.items():
                context.setdefault(str(k), v)

        rendered = template.format_map(_SafeFormatDict(context))
        if use_polish and self._polish_fn is not None:
            try:
                polished = self._polish_fn(stage_key, rendered, MappingProxyType(context))
                if isinstance(polished, str) and polished.strip():
                    return polished.strip()
            except Exception:
                # Fail safely back to the deterministic template line.
                return rendered
        return rendered


__all__ = [
    "DEFAULT_UI_TEMPLATES",
    "LIFECYCLE_STAGES",
    "AgentHierarchyView",
    "HierarchyMember",
    "PersonaUIFormatter",
    "PolishFn",
]
