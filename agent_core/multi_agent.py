"""Multi-agent coordination (Scope E).

An in-process registry and bounded message bus. IDs are validated, send
and broadcast updates are atomic with respect to capacity, and delegation
uses the shared orchestrator. This is a trusted in-process API: possession
of the system object is sufficient to address agents/read inboxes; it does
not provide remote identity authentication.
"""

from __future__ import annotations

import threading
import time
from dataclasses import dataclass

from agent_core.agent import Agent
from agent_core.errors import NotFoundError, ValidationError
from agent_core.orchestration import Orchestrator
from agent_core.security import validate_identifier, validate_input, validate_timeout

_MAX_MESSAGE_LEN = 50_000


@dataclass(frozen=True)
class Message:
    sender: str
    recipient: str
    content: str
    timestamp: float


class MultiAgentSystem:
    def __init__(
        self,
        orchestrator: Orchestrator | None = None,
        *,
        max_inbox_messages: int = 1000,
        max_total_messages: int = 100_000,
    ):
        for name, value in (("max_inbox_messages", max_inbox_messages), ("max_total_messages", max_total_messages)):
            if isinstance(value, bool) or not isinstance(value, int) or value < 1:
                raise ValidationError(f"{name} must be a positive integer")
        if orchestrator is not None and not isinstance(orchestrator, Orchestrator):
            raise ValidationError("orchestrator must be an Orchestrator")
        self.orchestrator = orchestrator if orchestrator is not None else Orchestrator()
        self._max_inbox_messages = max_inbox_messages
        self._max_total_messages = max_total_messages
        self._message_count = 0
        self._lock = threading.Lock()
        self._agents: dict[str, Agent] = {}
        self._inbox: dict[str, list[Message]] = {}

    def register(self, agent: Agent) -> None:
        if not isinstance(agent, Agent):
            raise ValidationError("agent must be an Agent instance")
        validate_identifier(agent.agent_id, field="agent_id")
        with self._lock:
            if agent.agent_id in self._agents:
                raise ValidationError(f"agent {agent.agent_id!r} already registered")
            self._agents[agent.agent_id] = agent
            self._inbox[agent.agent_id] = []

    def get_agent(self, agent_id: str) -> Agent:
        validate_identifier(agent_id, field="agent_id")
        with self._lock:
            agent = self._agents.get(agent_id)
        if agent is None:
            raise NotFoundError(f"unknown agent {agent_id!r}")
        return agent

    def list_agents(self) -> list[str]:
        with self._lock:
            return sorted(self._agents)

    def _validate_message(self, content: str) -> None:
        validate_input(content, field="content", max_len=_MAX_MESSAGE_LEN)
        if not content.strip():
            raise ValidationError("content must not be empty")

    def send(self, sender: str, recipient: str, content: str) -> Message:
        validate_identifier(sender, field="sender")
        validate_identifier(recipient, field="recipient")
        self._validate_message(content)
        with self._lock:
            if sender not in self._agents:
                raise NotFoundError(f"unknown sender {sender!r}")
            if recipient not in self._agents:
                raise NotFoundError(f"unknown recipient {recipient!r}")
            if len(self._inbox[recipient]) >= self._max_inbox_messages:
                raise ValidationError(f"inbox for {recipient!r} is full")
            if self._message_count >= self._max_total_messages:
                raise ValidationError("message bus capacity is full")
            msg = Message(sender=sender, recipient=recipient, content=content, timestamp=time.time())
            self._inbox[recipient].append(msg)
            self._message_count += 1
            return msg

    def broadcast(self, sender: str, content: str) -> list[Message]:
        validate_identifier(sender, field="sender")
        self._validate_message(content)
        with self._lock:
            if sender not in self._agents:
                raise NotFoundError(f"unknown sender {sender!r}")
            recipients = [aid for aid in self._agents if aid != sender]
            if self._message_count + len(recipients) > self._max_total_messages:
                raise ValidationError("message bus capacity is full")
            for recipient in recipients:
                if len(self._inbox[recipient]) >= self._max_inbox_messages:
                    raise ValidationError(f"inbox for {recipient!r} is full")
            now = time.time()
            messages = [
                Message(sender=sender, recipient=recipient, content=content, timestamp=now)
                for recipient in recipients
            ]
            for message in messages:
                self._inbox[message.recipient].append(message)
            self._message_count += len(messages)
            return messages

    def read_inbox(self, agent_id: str) -> list[Message]:
        validate_identifier(agent_id, field="agent_id")
        with self._lock:
            if agent_id not in self._agents:
                raise NotFoundError(f"unknown agent {agent_id!r}")
            return list(self._inbox[agent_id])

    def clear_inbox(self, agent_id: str) -> int:
        validate_identifier(agent_id, field="agent_id")
        with self._lock:
            if agent_id not in self._agents:
                raise NotFoundError(f"unknown agent {agent_id!r}")
            count = len(self._inbox[agent_id])
            self._inbox[agent_id].clear()
            self._message_count -= count
            return count

    def delegate(self, agent_id: str, prompt: str, *, timeout: float | None = None):
        agent = self.get_agent(agent_id)
        validate_input(prompt, field="prompt", max_len=100_000)
        if not prompt.strip():
            raise ValidationError("prompt must not be empty")
        effective_timeout = validate_timeout(
            self.orchestrator.config.default_timeout if timeout is None else timeout,
            field="timeout",
        )
        return self.orchestrator.submit(
            lambda: agent.run(prompt, timeout=effective_timeout),
            timeout=effective_timeout,
        )
