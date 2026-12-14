"""Provider abstraction (Scope H).

No real network access lives in this module. Production providers would
implement :class:`Provider` against a real transport; tests and offline
runs use :class:`MockProvider` + :class:`FakeTransport`, which are fully
deterministic and never touch the network.
"""

from __future__ import annotations

import threading
import time
from abc import ABC, abstractmethod
from dataclasses import dataclass, field

from agent_core.errors import ProviderError, TimeoutError, ValidationError
from agent_core.security import SecretRedactor, validate_input, validate_timeout


@dataclass
class ProviderResponse:
    text: str
    model: str = "mock-1"
    tokens: int = 0


class Provider(ABC):
    """Abstract LLM/provider interface."""

    @abstractmethod
    def complete(self, prompt: str, *, timeout: float = 30.0) -> ProviderResponse:
        """Return a completion for ``prompt`` or raise ProviderError/TimeoutError."""


class FakeTransport:
    """Deterministic fake transport — no sockets, no HTTP.

    Behaviour is scripted per call index via ``script``: each entry is
    either a string (returned as the response text), an exception
    instance (raised), or a ``("sleep", seconds, text)`` tuple.
    When the script is exhausted, a deterministic echo is returned.
    Thread-safe so concurrency tests can share one transport.
    """

    def __init__(self, script: list | None = None):
        self._script = list(script or [])
        self._lock = threading.Lock()
        self.calls: list[str] = []

    def send(self, prompt: str, *, timeout: float = 30.0) -> str:
        validate_input(prompt, field="prompt", max_len=100_000)
        timeout = validate_timeout(timeout)
        with self._lock:
            self.calls.append(prompt)
            idx = len(self.calls) - 1
            entry = self._script[idx] if idx < len(self._script) else None
        if entry is None:
            return f"echo:{prompt}"
        if isinstance(entry, BaseException):
            raise entry
        if isinstance(entry, tuple) and entry and entry[0] == "sleep":
            if len(entry) != 3:
                raise ProviderError("invalid fake transport sleep script")
            _, seconds, text = entry
            seconds = validate_timeout(seconds, field="scripted sleep")
            if seconds > timeout:
                raise TimeoutError(f"transport exceeded timeout {timeout}s")
            time.sleep(seconds)
            return str(text)
        return str(entry)


class MockProvider(Provider):
    """Deterministic provider backed by a FakeTransport."""

    def __init__(self, transport: FakeTransport | None = None, model: str = "mock-1"):
        if not isinstance(model, str) or not model.strip():
            raise ValidationError("model must be a non-empty string")
        if transport is not None and not callable(getattr(transport, "send", None)):
            raise ValidationError("transport must implement send(prompt, timeout=...)")
        self.transport = transport if transport is not None else FakeTransport()
        self.model = model

    def complete(self, prompt: str, *, timeout: float = 30.0) -> ProviderResponse:
        validate_input(prompt, field="prompt", max_len=100_000)
        timeout = validate_timeout(timeout)
        try:
            text = self.transport.send(prompt, timeout=timeout)
        except TimeoutError as exc:
            raise TimeoutError(SecretRedactor.redact(str(exc))) from exc
        except ProviderError as exc:
            raise ProviderError(SecretRedactor.redact(str(exc))) from exc
        except Exception as exc:  # transport raised something unexpected
            raise ProviderError(f"transport failure: {type(exc).__name__}") from exc
        validate_input(text, field="provider response", max_len=100_000)
        return ProviderResponse(text=text, model=self.model, tokens=len(text.split()))
