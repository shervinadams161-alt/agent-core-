"""Shared test fixtures. All tests use a temporary SQLite database and real services."""

from __future__ import annotations

from collections.abc import Iterator
from pathlib import Path

import pytest

from agent_core.bootstrap import Container, build_container
from agent_core.clock import ManualClock
from agent_core.config import Settings


@pytest.fixture()
def settings(tmp_path: Path) -> Settings:
    return Settings(
        db_path=str(tmp_path / "agent_core.db"),
        api_host="127.0.0.1",
        api_port=0,
        api_token="test-token",
        operator_key="test-operator-key",
        log_level="ERROR",
        model_provider="mock",
        model="mock-fast",
    )


@pytest.fixture()
def container(settings: Settings) -> Iterator[Container]:
    c = build_container(settings, env={})
    try:
        yield c
    finally:
        c.close()


@pytest.fixture()
def manual_clock() -> ManualClock:
    return ManualClock()


@pytest.fixture()
def clock_container(settings: Settings, manual_clock: ManualClock) -> Iterator[Container]:
    """Container whose clock can be advanced (approval expiry tests)."""
    c = build_container(settings, clock=manual_clock, env={})
    try:
        yield c
    finally:
        c.close()
