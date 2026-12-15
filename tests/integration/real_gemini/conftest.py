"""Pytest configuration for the opt-in real Gemini suite.

* An autouse fixture gates **every** test in this directory on the explicit
  opt-in flag plus a credential, so a test added here can never accidentally
  run against the real API.
* Registers the terminal summary that reports the token usage Gemini returned
  during a real run.

Nothing here makes network calls or reads/persists the key value.
"""

from __future__ import annotations

from collections.abc import Iterator
from typing import Any

import pytest

from .support import USAGE_RECORDS, require_real_gemini


@pytest.fixture(autouse=True)
def _gate_real_gemini() -> Iterator[None]:
    """Skip every test unless a key is present AND opt-in is explicit."""
    require_real_gemini()
    yield


def pytest_terminal_summary(terminalreporter: Any, exitstatus: int, config: Any) -> None:
    """Print a short real-run summary of the token usage Gemini reported."""
    if not USAGE_RECORDS:
        return
    terminalreporter.write_sep("=", "real Gemini API usage (reported by Gemini)")
    total_in = 0
    total_out = 0
    for record in USAGE_RECORDS:
        total_in += record["input_tokens"]
        total_out += record["output_tokens"]
        terminalreporter.write_line(
            f"{record['test']}: model={record['model']} "
            f"input_tokens={record['input_tokens']} "
            f"output_tokens={record['output_tokens']} "
            f"total_tokens={record['total_tokens']}"
        )
    terminalreporter.write_line(
        f"TOTAL: input_tokens={total_in} output_tokens={total_out} "
        f"total_tokens={total_in + total_out}"
    )
