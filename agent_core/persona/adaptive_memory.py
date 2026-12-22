"""Bounded, allowlist-enforced adaptive behavior memory for the Persona Layer.

Core identity fields (``persona_id``, ``display_name``, ``identity_statement``,
``immutable_rules``, ``role_labels``, ``system_prompt``, ``core_persona``) are
explicitly forbidden. Only approved behavioral preferences and interaction notes
may evolve over time, strictly scoped per ``user_id``.
"""

from __future__ import annotations

import contextlib
import json
import os
import re
import tempfile
import threading
import unicodedata
from collections.abc import Mapping
from dataclasses import dataclass, field
from datetime import UTC, datetime
from pathlib import Path
from types import MappingProxyType
from typing import Any

from ..errors import AgentCoreError

ALLOWED_BEHAVIOR_KEYS: frozenset[str] = frozenset(
    {
        "tone_warmth",
        "verbosity",
        "humor_level",
        "formality",
        "preferred_language",
        "explanation_style",
        "interaction_notes",
        "user_habits",
    }
)

FORBIDDEN_IDENTITY_KEYS: frozenset[str] = frozenset(
    {
        "persona_id",
        "display_name",
        "identity_statement",
        "immutable_rules",
        "voice_guidelines",
        "role_labels",
        "ui_templates",
        "system_prompt",
        "core_persona",
        "identity",
        "rules",
        "name",
    }
)

_LIST_KEYS: frozenset[str] = frozenset({"interaction_notes", "user_habits"})
_DEFAULT_MAX_LIST_ITEMS = 25
_DEFAULT_MAX_NOTE_CHARS = 240
_DEFAULT_MAX_PREF_CHARS = 160

# Heading syntax used by the system prompt (``=== TITLE ===``) and by Markdown (``# Title``).
_HEADING_MARKERS = re.compile(r"={3,}|(?<!\S)#{1,6}(?=\s|$)")


class PersonaBoundaryError(AgentCoreError):
    """Raised when an update attempts to mutate locked identity or unknown keys."""

    code: str = "persona_boundary_violation"
    http_status: int = 403


def _utc_now_iso() -> str:
    return datetime.now(UTC).isoformat()


def _validate_behavior_key(key: str) -> str:
    normalized = key.strip()
    if not normalized:
        raise PersonaBoundaryError(
            "behavior preference key cannot be empty",
            details={"reason": "empty_key"},
        )
    if normalized in FORBIDDEN_IDENTITY_KEYS:
        raise PersonaBoundaryError(
            f"cannot modify locked identity field '{normalized}' via adaptive memory",
            details={"key": normalized, "reason": "forbidden_identity_key"},
        )
    if normalized not in ALLOWED_BEHAVIOR_KEYS:
        raise PersonaBoundaryError(
            f"behavior key '{normalized}' is not in ALLOWED_BEHAVIOR_KEYS",
            details={
                "key": normalized,
                "reason": "unknown_key",
                "allowed_keys": sorted(ALLOWED_BEHAVIOR_KEYS),
            },
        )
    return normalized


@dataclass(frozen=True, slots=True)
class AdaptiveBehaviorSnapshot:
    """Immutable view of one user's adaptive preferences and interaction notes."""

    user_id: str
    preferences: Mapping[str, str]
    interaction_notes: tuple[str, ...]
    user_habits: tuple[str, ...]
    revision: int
    updated_at: str | None = None

    def __post_init__(self) -> None:
        object.__setattr__(self, "preferences", MappingProxyType(dict(self.preferences)))
        object.__setattr__(self, "interaction_notes", tuple(self.interaction_notes))
        object.__setattr__(self, "user_habits", tuple(self.user_habits))

    def to_dict(self) -> dict[str, Any]:
        return {
            "user_id": self.user_id,
            "preferences": dict(self.preferences),
            "interaction_notes": list(self.interaction_notes),
            "user_habits": list(self.user_habits),
            "revision": self.revision,
            "updated_at": self.updated_at,
        }


@dataclass(slots=True)
class _UserBucket:
    preferences: dict[str, str] = field(default_factory=dict)
    interaction_notes: list[str] = field(default_factory=list)
    user_habits: list[str] = field(default_factory=list)
    revision: int = 0
    updated_at: str | None = None
    history: list[dict[str, Any]] = field(default_factory=list)

    def to_payload(self) -> dict[str, Any]:
        return {
            "preferences": dict(self.preferences),
            "interaction_notes": list(self.interaction_notes),
            "user_habits": list(self.user_habits),
            "revision": self.revision,
            "updated_at": self.updated_at,
        }

    def push_history(self, max_history: int) -> None:
        self.history.append(self.to_payload())
        if len(self.history) > max_history:
            del self.history[: len(self.history) - max_history]


def sanitize_hint_text(value: str) -> str:
    """Flatten user-influenced text to one line with no heading markers.

    Every Unicode line break collapses to a space and other control characters are
    dropped, so a stored value cannot start a new line in the system prompt.
    """
    flat = " ".join(str(value).split())
    visible = "".join(ch for ch in flat if unicodedata.category(ch) != "Cc")
    return " ".join(_HEADING_MARKERS.sub(" ", visible).split())


def render_hint_lines(snapshot: AdaptiveBehaviorSnapshot) -> list[str]:
    """Render a snapshot as prompt lines, one sanitized value per line."""
    lines: list[str] = []
    for key in sorted(snapshot.preferences):
        value = sanitize_hint_text(snapshot.preferences[key])
        if value:
            lines.append(f"- {sanitize_hint_text(key)}: {value}")
    for title, items in (
        ("observed_habits", snapshot.user_habits),
        ("interaction_notes", snapshot.interaction_notes),
    ):
        cleaned = [text for text in map(sanitize_hint_text, items) if text]
        if cleaned:
            lines.append(f"- {title}:")
            lines.extend(f"  * {text}" for text in cleaned)
    return lines


class AdaptiveBehaviorStore:
    """Thread-safe adaptive behavior store with strict allowlist enforcement.

    Supports pure in-memory operation or atomic JSON persistence (write to
    sibling temp file + ``os.replace``). Never modifies locked core persona data.
    """

    def __init__(
        self,
        persistence_path: str | Path | None = None,
        *,
        max_list_items: int = _DEFAULT_MAX_LIST_ITEMS,
        max_note_chars: int = _DEFAULT_MAX_NOTE_CHARS,
        max_pref_chars: int = _DEFAULT_MAX_PREF_CHARS,
        max_history: int = 10,
    ) -> None:
        self._path = Path(persistence_path) if persistence_path is not None else None
        self._max_list_items = max(1, int(max_list_items))
        self._max_note_chars = max(16, int(max_note_chars))
        self._max_pref_chars = max(8, int(max_pref_chars))
        self._max_history = max(1, int(max_history))
        self._lock = threading.RLock()
        self._users: dict[str, _UserBucket] = {}
        self._audit_rejections: list[dict[str, Any]] = []
        if self._path is not None and self._path.exists():
            self._load_locked()

    def _bucket_locked(self, user_id: str) -> _UserBucket:
        uid = user_id.strip() or "default"
        bucket = self._users.get(uid)
        if bucket is None:
            bucket = _UserBucket()
            self._users[uid] = bucket
        return bucket

    def _audit_reject_locked(self, user_id: str, key: str, reason: str) -> None:
        self._audit_rejections.append(
            {
                "ts": _utc_now_iso(),
                "user_id": user_id,
                "key": key,
                "reason": reason,
            }
        )
        if len(self._audit_rejections) > 100:
            del self._audit_rejections[: len(self._audit_rejections) - 100]

    def _validate_for_user_locked(self, user_id: str, key: str) -> str:
        try:
            return _validate_behavior_key(key)
        except PersonaBoundaryError as exc:
            self._audit_reject_locked(
                user_id, key, str(exc.details.get("reason", "boundary_violation"))
            )
            raise

    def record_preference(
        self,
        key: str,
        value: str,
        *,
        user_id: str = "default",
    ) -> AdaptiveBehaviorSnapshot:
        """Update an allowlisted scalar preference (or append to a list key)."""
        with self._lock:
            checked = self._validate_for_user_locked(user_id, key)
            if checked in _LIST_KEYS:
                return self._append_list_item_locked(user_id, checked, value)
            cleaned = str(value).strip()[: self._max_pref_chars]
            bucket = self._bucket_locked(user_id)
            bucket.push_history(self._max_history)
            bucket.preferences[checked] = cleaned
            bucket.revision += 1
            bucket.updated_at = _utc_now_iso()
            self._save_locked()
            return self._snapshot_locked(user_id)

    def record_interaction_note(
        self,
        note: str,
        *,
        user_id: str = "default",
        habit: bool = False,
    ) -> AdaptiveBehaviorSnapshot:
        """Append a bounded interaction note or observed user habit."""
        target_key = "user_habits" if habit else "interaction_notes"
        with self._lock:
            return self._append_list_item_locked(user_id, target_key, note)

    def _append_list_item_locked(
        self,
        user_id: str,
        target_key: str,
        raw: str,
    ) -> AdaptiveBehaviorSnapshot:
        cleaned = str(raw).strip()[: self._max_note_chars]
        if not cleaned:
            return self._snapshot_locked(user_id)
        bucket = self._bucket_locked(user_id)
        bucket.push_history(self._max_history)
        items = bucket.user_habits if target_key == "user_habits" else bucket.interaction_notes
        if cleaned not in items:
            items.append(cleaned)
        if len(items) > self._max_list_items:
            del items[: len(items) - self._max_list_items]
        bucket.revision += 1
        bucket.updated_at = _utc_now_iso()
        self._save_locked()
        return self._snapshot_locked(user_id)

    def snapshot(self, user_id: str = "default") -> AdaptiveBehaviorSnapshot:
        with self._lock:
            return self._snapshot_locked(user_id)

    def _snapshot_locked(self, user_id: str) -> AdaptiveBehaviorSnapshot:
        uid = user_id.strip() or "default"
        bucket = self._users.get(uid)
        if bucket is None:
            return AdaptiveBehaviorSnapshot(
                user_id=uid,
                preferences={},
                interaction_notes=(),
                user_habits=(),
                revision=0,
                updated_at=None,
            )
        return AdaptiveBehaviorSnapshot(
            user_id=uid,
            preferences=dict(bucket.preferences),
            interaction_notes=tuple(bucket.interaction_notes),
            user_habits=tuple(bucket.user_habits),
            revision=bucket.revision,
            updated_at=bucket.updated_at,
        )

    def render_prompt_hints(self, user_id: str = "default") -> str:
        """Render soft, non-authoritative preference hints for prompt assembly."""
        return "\n".join(render_hint_lines(self.snapshot(user_id)))

    def rollback(self, user_id: str = "default") -> AdaptiveBehaviorSnapshot:
        """Restore the previous adaptive state for ``user_id`` if history exists."""
        with self._lock:
            bucket = self._bucket_locked(user_id)
            if not bucket.history:
                return self._snapshot_locked(user_id)
            prev = bucket.history.pop()
            bucket.preferences = dict(prev.get("preferences") or {})
            bucket.interaction_notes = list(prev.get("interaction_notes") or [])
            bucket.user_habits = list(prev.get("user_habits") or [])
            bucket.revision = int(prev.get("revision", max(0, bucket.revision - 1)))
            bucket.updated_at = prev.get("updated_at")
            self._save_locked()
            return self._snapshot_locked(user_id)

    def reset_user(self, user_id: str = "default") -> AdaptiveBehaviorSnapshot:
        """Clear all adaptive preferences/notes for ``user_id``."""
        with self._lock:
            uid = user_id.strip() or "default"
            self._users.pop(uid, None)
            self._save_locked()
            return self._snapshot_locked(uid)

    def audit_rejections(self) -> tuple[dict[str, Any], ...]:
        """Return a copy of recent rejected boundary-violation attempts."""
        with self._lock:
            return tuple(dict(item) for item in self._audit_rejections)

    def _save_locked(self) -> None:
        if self._path is None:
            return
        self._path.parent.mkdir(parents=True, exist_ok=True)
        payload = {
            "version": 1,
            "users": {uid: bucket.to_payload() for uid, bucket in sorted(self._users.items())},
        }
        fd, tmp_name = tempfile.mkstemp(
            prefix=".persona_adaptive_", suffix=".tmp", dir=str(self._path.parent)
        )
        try:
            with os.fdopen(fd, "w", encoding="utf-8") as fh:
                json.dump(payload, fh, ensure_ascii=False, indent=2)
                fh.flush()
                os.fsync(fh.fileno())
            os.replace(tmp_name, self._path)
        except BaseException:
            with contextlib.suppress(OSError):
                os.unlink(tmp_name)
            raise

    def _load_locked(self) -> None:
        assert self._path is not None
        raw = json.loads(self._path.read_text(encoding="utf-8"))
        users = raw.get("users") if isinstance(raw, Mapping) else {}
        if not isinstance(users, Mapping):
            return
        for uid, data in users.items():
            if not isinstance(uid, str) or not isinstance(data, Mapping):
                continue
            bucket = _UserBucket(
                preferences={
                    str(k): str(v)
                    for k, v in (data.get("preferences") or {}).items()
                    if str(k) in ALLOWED_BEHAVIOR_KEYS and str(k) not in _LIST_KEYS
                },
                interaction_notes=[str(x) for x in (data.get("interaction_notes") or [])][
                    -self._max_list_items :
                ],
                user_habits=[str(x) for x in (data.get("user_habits") or [])][
                    -self._max_list_items :
                ],
                revision=int(data.get("revision", 0) or 0),
                updated_at=data.get("updated_at")
                if isinstance(data.get("updated_at"), str)
                else None,
            )
            self._users[uid] = bucket


__all__ = [
    "ALLOWED_BEHAVIOR_KEYS",
    "FORBIDDEN_IDENTITY_KEYS",
    "AdaptiveBehaviorSnapshot",
    "AdaptiveBehaviorStore",
    "PersonaBoundaryError",
]
