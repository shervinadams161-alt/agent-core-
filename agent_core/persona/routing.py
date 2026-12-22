"""Task-based model routing helper designed to compose with ModelRouter."""

from __future__ import annotations

from collections.abc import Mapping, Sequence
from dataclasses import dataclass
from types import MappingProxyType

DEFAULT_FAST_FLASH_MODELS: tuple[str, ...] = ("gemini-3.5-flash-lite",)
DEFAULT_DEEP_MODELS: tuple[str, ...] = (
    "gemini-4-hydrogen",
    "gemini-4-carbon",
    "gemini-3.5-flash-lite",
)
DEFAULT_GENERAL_MODELS: tuple[str, ...] = (
    "gemini-4-carbon",
    "gemini-3.5-flash-lite",
)

DEFAULT_TASK_MODEL_MAP: Mapping[str, tuple[str, ...]] = MappingProxyType(
    {
        "chat": DEFAULT_FAST_FLASH_MODELS,
        "persona_reply": DEFAULT_FAST_FLASH_MODELS,
        "ui_format": DEFAULT_FAST_FLASH_MODELS,
        "coding": DEFAULT_DEEP_MODELS,
        "debug": DEFAULT_DEEP_MODELS,
        "deep_reasoning": DEFAULT_DEEP_MODELS,
        "analysis": DEFAULT_GENERAL_MODELS,
        "tools": DEFAULT_GENERAL_MODELS,
        "other": DEFAULT_GENERAL_MODELS,
    }
)


@dataclass(frozen=True, slots=True)
class TaskModelPolicy:
    """Data-driven mapping from task categories to ordered model fallbacks."""

    task_models: Mapping[str, tuple[str, ...]] = ()  # type: ignore[assignment]
    default_models: tuple[str, ...] = DEFAULT_GENERAL_MODELS

    def __post_init__(self) -> None:
        normalized: dict[str, tuple[str, ...]] = {}
        source = (
            self.task_models if isinstance(self.task_models, Mapping) else DEFAULT_TASK_MODEL_MAP
        )
        for raw_key, raw_models in source.items():
            key = str(raw_key).strip().lower()
            models = self._dedupe_models(raw_models)
            if key and models:
                normalized[key] = models
        defaults = self._dedupe_models(self.default_models) or DEFAULT_FAST_FLASH_MODELS
        object.__setattr__(self, "task_models", MappingProxyType(normalized))
        object.__setattr__(self, "default_models", defaults)

    @staticmethod
    def _dedupe_models(models: Sequence[str]) -> tuple[str, ...]:
        seen: set[str] = set()
        out: list[str] = []
        for raw in models:
            name = str(raw).strip()
            if name and name not in seen:
                seen.add(name)
                out.append(name)
        return tuple(out)

    @classmethod
    def default_policy(
        cls,
        *,
        overrides: Mapping[str, Sequence[str]] | None = None,
        default_models: Sequence[str] | None = None,
    ) -> TaskModelPolicy:
        merged: dict[str, tuple[str, ...]] = dict(DEFAULT_TASK_MODEL_MAP)
        if overrides:
            for k, seq in overrides.items():
                deduped = cls._dedupe_models(seq)
                if k.strip() and deduped:
                    merged[k.strip().lower()] = deduped
        return cls(
            task_models=merged,
            default_models=tuple(default_models) if default_models else DEFAULT_GENERAL_MODELS,
        )

    def select_models(self, task_kind: str) -> tuple[str, ...]:
        """Return ordered candidate model names for ``task_kind``."""
        key = (task_kind or "").strip().lower()
        return self.task_models.get(key, self.default_models)

    def primary_and_fallbacks(self, task_kind: str) -> tuple[str, tuple[str, ...]]:
        """Return ``(primary_model, fallback_models)`` for ``task_kind``."""
        ordered = self.select_models(task_kind)
        return ordered[0], ordered[1:]


__all__ = [
    "DEFAULT_DEEP_MODELS",
    "DEFAULT_FAST_FLASH_MODELS",
    "DEFAULT_GENERAL_MODELS",
    "DEFAULT_TASK_MODEL_MAP",
    "TaskModelPolicy",
]
