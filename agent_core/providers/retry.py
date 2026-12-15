"""Bounded retry execution with exponential backoff.

Retry rules (the same rules the router and providers rely on):

* Only errors marked ``retryable`` are retried — authentication failures,
  invalid requests, invalid responses and stream interruptions are not.
* Attempts are strictly bounded by the policy (``max_attempts``), including
  the first attempt.
* The number of sleeps is injected (``sleep``) so tests run without real
  delays.
* A non-idempotent operation must be explicitly marked safe to retry; the
  default is ``idempotent=False`` so nothing is retried silently.

The retry loop returns ``(result, attempts)``; when every attempt fails the
last normalized error is raised unchanged (its cause is preserved).
"""

from __future__ import annotations

import time
from collections.abc import Callable
from dataclasses import dataclass
from typing import TypeVar

from ..errors import ProviderError
from .config import RetryPolicy

T = TypeVar("T")


@dataclass(frozen=True, slots=True)
class RetryOutcome:
    attempts: int
    retries: int
    last_delay_seconds: float


def is_retryable(error: BaseException) -> bool:
    """True only for normalized provider errors explicitly marked retryable."""
    return isinstance(error, ProviderError) and bool(error.retryable)


def run_with_retries(
    operation: Callable[[], T],
    *,
    policy: RetryPolicy,
    idempotent: bool = False,
    sleep: Callable[[float], None] = time.sleep,
    on_retry: Callable[[int, float, BaseException], None] | None = None,
) -> tuple[T, RetryOutcome]:
    """Run ``operation`` with bounded retries.

    ``idempotent`` must be True for the operation to be retried at all; a
    non-idempotent operation runs exactly once even if it raises a retryable
    error, so external side effects are never duplicated silently.
    """
    policy.validate()
    max_attempts = policy.max_attempts if idempotent else 1
    attempt = 0
    last_error: BaseException | None = None
    last_delay = 0.0
    while attempt < max_attempts:
        attempt += 1
        try:
            result = operation()
        except BaseException as exc:
            last_error = exc
            if not is_retryable(exc) or attempt >= max_attempts:
                raise
            delay = policy.delay_for(attempt)
            retry_after = getattr(exc, "retry_after_seconds", None)
            if isinstance(retry_after, int | float) and retry_after > 0:
                delay = max(delay, min(float(retry_after), policy.max_delay_seconds))
            last_delay = delay
            if on_retry is not None:
                on_retry(attempt, delay, exc)
            sleep(delay)
            continue
        return result, RetryOutcome(
            attempts=attempt,
            retries=attempt - 1,
            last_delay_seconds=last_delay,
        )
    # Unreachable: the loop either returns or raises.
    assert last_error is not None
    raise last_error


__all__ = ["RetryOutcome", "is_retryable", "run_with_retries"]
