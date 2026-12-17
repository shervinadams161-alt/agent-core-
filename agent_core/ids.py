"""Identifier generation with fixed, recognisable prefixes."""

from __future__ import annotations

import secrets

AUDIT_ALPHABET = "0123456789abcdefghjkmnpqrstvwxyz"  # Crockford-like, no ambiguous chars


def new_id(prefix: str, *, length: int = 12) -> str:
    """Return ``<prefix>_<random>`` using a non-ambiguous lowercase alphabet."""
    body = "".join(secrets.choice(AUDIT_ALPHABET) for _ in range(length))
    return f"{prefix}_{body}"


def agent_id() -> str:
    return new_id("agt")


def session_id() -> str:
    return new_id("ses")


def task_id() -> str:
    return new_id("tsk")


def approval_id() -> str:
    return new_id("apr")


def execution_id() -> str:
    return new_id("exe")


def event_id() -> str:
    return new_id("evt")


def trace_id() -> str:
    return new_id("trc", length=16)


def message_id() -> str:
    return new_id("msg")


def model_request_id() -> str:
    return new_id("req", length=16)


def model_invocation_id() -> str:
    return new_id("minv")


def proposal_id() -> str:
    return new_id("prp")


def step_id() -> str:
    return new_id("stp")


def memory_id() -> str:
    return new_id("mem")


def plan_id() -> str:
    return new_id("pln")
