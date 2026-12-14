"""Agent lifecycle (Scope B).

States: CREATED -> RUNNING -> PAUSED -> RUNNING -> STOPPED, plus
CREATED -> STOPPED. A stop prevents new runs; a completion already in
flight may still finish. State transitions and turn numbering are
thread-safe.
"""

from __future__ import annotations

import threading
from collections import deque
from enum import Enum

from agent_core.config import AgentConfig
from agent_core.errors import ProviderError, StateError, TimeoutError as AgentTimeoutError, ValidationError
from agent_core.memory import MemoryManager
from agent_core.providers import Provider
from agent_core.security import SecretRedactor, validate_identifier, validate_input, validate_timeout


class AgentState(str, Enum):
    CREATED = "created"
    RUNNING = "running"
    PAUSED = "paused"
    STOPPED = "stopped"


_ALLOWED = {
    AgentState.CREATED: {AgentState.RUNNING, AgentState.STOPPED},
    AgentState.RUNNING: {AgentState.PAUSED, AgentState.STOPPED},
    AgentState.PAUSED: {AgentState.RUNNING, AgentState.STOPPED},
    AgentState.STOPPED: set(),
}


class Agent:
    def __init__(
        self,
        agent_id: str,
        provider: Provider,
        memory: MemoryManager | None = None,
        *,
        system_prompt: str = "",
        config: AgentConfig | None = None,
    ):
        validate_identifier(agent_id, field="agent_id")
        validate_input(system_prompt, field="system_prompt", max_len=100_000)
        if not callable(getattr(provider, "complete", None)):
            raise ValidationError("provider must implement complete(prompt, timeout=...)")
        if config is not None and not isinstance(config, AgentConfig):
            raise ValidationError("config must be an AgentConfig")
        if memory is not None and not callable(getattr(memory, "store", None)):
            raise ValidationError("memory must implement store(agent_id, key, value)")
        self.config = config if config is not None else AgentConfig()
        self.agent_id = agent_id
        self.provider = provider
        self.memory = memory if memory is not None else MemoryManager(self.config.max_memory_entries)
        self.system_prompt = system_prompt
        self._lock = threading.Lock()
        self._state = AgentState.CREATED
        self._history: deque[str] = deque()
        self._history_chars = 0
        self._turn_counter = 0

    @property
    def state(self) -> AgentState:
        with self._lock:
            return self._state

    def transition(self, target: AgentState) -> AgentState:
        if not isinstance(target, AgentState):
            raise StateError(f"unknown agent state {target!r}")
        with self._lock:
            if target not in _ALLOWED[self._state]:
                raise StateError(f"invalid transition {self._state.value} -> {target.value}")
            self._state = target
            return self._state

    def start(self) -> AgentState:
        return self.transition(AgentState.RUNNING)

    def pause(self) -> AgentState:
        return self.transition(AgentState.PAUSED)

    def resume(self) -> AgentState:
        return self.transition(AgentState.RUNNING)

    def stop(self) -> AgentState:
        return self.transition(AgentState.STOPPED)

    def run(self, prompt: str, *, timeout: float | None = None) -> str:
        """Run one completion. New calls require the RUNNING state."""
        validate_input(prompt, field="prompt", max_len=100_000)
        if not prompt.strip():
            raise ValidationError("prompt must not be empty")
        timeout = validate_timeout(
            self.config.default_timeout if timeout is None else timeout,
            field="timeout",
        )
        with self._lock:
            if self._state != AgentState.RUNNING:
                raise StateError(f"agent is {self._state.value}, not running")
        full_prompt = f"{self.system_prompt}\n{prompt}" if self.system_prompt else prompt
        validate_input(full_prompt, field="combined prompt", max_len=100_000)
        try:
            response = self.provider.complete(full_prompt, timeout=timeout)
        except ProviderError as exc:
            raise ProviderError(SecretRedactor.redact(str(exc))) from exc
        except AgentTimeoutError as exc:
            raise AgentTimeoutError(SecretRedactor.redact(str(exc))) from exc
        except Exception as exc:
            raise ProviderError(f"provider failure: {type(exc).__name__}") from exc
        if not isinstance(getattr(response, "text", None), str):
            raise ValidationError("provider response must contain string text")
        validate_input(response.text, field="provider response", max_len=100_000)
        with self._lock:
            # Monotonic turn IDs and bounded prompt history are updated in
            # the same critical section as concurrent runs complete.
            self._turn_counter += 1
            turn = self._turn_counter
            self._history.append(prompt)
            self._history_chars += len(prompt)
            while self._history and (
                len(self._history) > self.config.max_agent_history
                or self._history_chars > self.config.max_agent_history_chars
            ):
                self._history_chars -= len(self._history.popleft())
        self.memory.store(self.agent_id, f"turn-{turn}", response.text)
        return response.text

    @property
    def history(self) -> list[str]:
        with self._lock:
            return list(self._history)
