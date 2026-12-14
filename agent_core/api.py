"""In-process API facade (Scope F), not a network server.

Methods return ``(status_code, payload)`` for offline integration tests.
API-key checks are optional and must be enabled before an adapter exposes
this facade outside the process. A single configured key maps to the fixed
``api-key`` principal (or ``anonymous`` when auth is disabled), preventing
client-supplied caller IDs from impersonating granted principals. All users
with one shared key have the same task/tool visibility.
"""

from __future__ import annotations

from agent_core.config import AgentConfig
from agent_core.errors import AuthorizationError, NotFoundError, ValidationError
from agent_core.orchestration import Orchestrator
from agent_core.security import SecretRedactor, keys_match
from agent_core.tools import ToolRegistry


class AgentAPI:
    def __init__(
        self,
        orchestrator: Orchestrator | None = None,
        tools: ToolRegistry | None = None,
        config: AgentConfig | None = None,
    ):
        if config is not None and not isinstance(config, AgentConfig):
            raise ValidationError("config must be an AgentConfig")
        if orchestrator is not None and not isinstance(orchestrator, Orchestrator):
            raise ValidationError("orchestrator must be an Orchestrator")
        if tools is not None and not isinstance(tools, ToolRegistry):
            raise ValidationError("tools must be a ToolRegistry")
        self.config = config if config is not None else AgentConfig()
        self.orchestrator = orchestrator if orchestrator is not None else Orchestrator(self.config)
        self.tools = tools if tools is not None else ToolRegistry(strict=self.config.strict_tool_permissions)

    def _auth(self, api_key: str | None) -> tuple[int, dict] | None:
        if not self.config.require_api_key:
            return None
        if api_key is None or not keys_match(api_key, self.config.api_key):
            return 401, {"error": "unauthorized"}
        return None

    @staticmethod
    def _err(status: int, message: str) -> tuple[int, dict]:
        return status, {"error": SecretRedactor.redact(message)}

    def health(self) -> tuple[int, dict]:
        """Unauthenticated liveness endpoint; it exposes no task data."""
        return 200, {"status": "ok", "version": "0.1.0"}

    def submit_task(
        self,
        prompt: str,
        *,
        api_key: str | None = None,
        timeout: float | None = None,
    ) -> tuple[int, dict]:
        auth = self._auth(api_key)
        if auth:
            return auth
        try:
            task = self.orchestrator.submit_prompt(_EchoProvider(), prompt, timeout=timeout)
        except ValidationError as exc:
            return self._err(400, str(exc))
        return 202, {"task_id": task.id, "status": task.status.value}

    def submit_fn(
        self,
        fn,
        *,
        api_key: str | None = None,
        timeout: float | None = None,
    ) -> tuple[int, dict]:
        """Submit an in-process callable; never expose this as a remote endpoint."""
        auth = self._auth(api_key)
        if auth:
            return auth
        try:
            task = self.orchestrator.submit(fn, timeout=timeout)
        except ValidationError as exc:
            return self._err(400, str(exc))
        return 202, {"task_id": task.id, "status": task.status.value}

    def get_task(self, task_id: str, *, api_key: str | None = None) -> tuple[int, dict]:
        auth = self._auth(api_key)
        if auth:
            return auth
        try:
            task = self.orchestrator.get(task_id)
        except (NotFoundError, ValidationError) as exc:
            return self._err(404 if isinstance(exc, NotFoundError) else 400, str(exc))
        return 200, {
            "task_id": task.id,
            "status": task.status.value,
            "result": task.result,
            "error": SecretRedactor.redact(task.error) if task.error else None,
            "attempts": task.attempts,
        }

    def cancel_task(self, task_id: str, *, api_key: str | None = None) -> tuple[int, dict]:
        auth = self._auth(api_key)
        if auth:
            return auth
        try:
            accepted = self.orchestrator.cancel(task_id)
        except NotFoundError as exc:
            return self._err(404, str(exc))
        except ValidationError as exc:
            return self._err(400, str(exc))
        return 200, {"task_id": task_id, "cancelled": accepted}

    def execute_tool(
        self,
        tool_name: str,
        args: dict,
        *,
        api_key: str | None = None,
    ) -> tuple[int, dict]:
        auth = self._auth(api_key)
        if auth:
            return auth
        principal = "api-key" if self.config.require_api_key else "anonymous"
        try:
            result = self.tools.execute(tool_name, args, caller=principal)
        except AuthorizationError as exc:
            return self._err(403, str(exc))
        except NotFoundError as exc:
            return self._err(404, str(exc))
        except ValidationError as exc:
            return self._err(400, str(exc))
        except Exception:
            # Do not leak handler exceptions or stack details across the API.
            return 500, {"error": "tool execution failed"}
        return 200, {"tool": tool_name, "result": result}


class _EchoProvider:
    """Deterministic local provider for API submit_task (no network)."""

    def complete(self, prompt: str, *, timeout: float = 30.0):
        from agent_core.providers import ProviderResponse

        return ProviderResponse(text=f"echo:{prompt}", model="echo-1", tokens=len(prompt.split()))
