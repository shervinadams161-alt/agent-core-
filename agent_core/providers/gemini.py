"""Google Gemini API provider via Google AI Studio (stdlib HTTP, no SDK).

Wire protocol (Generative Language API ``v1beta``):

* unary: ``POST {base_url}/v1beta/models/{model}:generateContent``
* streaming: ``POST {base_url}/v1beta/models/{model}:streamGenerateContent?alt=sse``
* model discovery: ``GET {base_url}/v1beta/models?pageSize=…`` (read-only, free)

Authentication uses the ``x-goog-api-key`` request header — never the ``key``
query parameter — so the API key never appears in URLs, access logs or
intermediary tooling.

The provider translates to/from the neutral contracts in
:mod:`agent_core.providers.base` and normalizes every upstream failure into a
:class:`~agent_core.errors.ProviderError` subclass carrying the upstream HTTP
status and Google error status — without ever exposing the API key or request
headers (upstream messages are sanitized so a reflected key is redacted).

Model identifiers are configuration, not code: the built-in catalogue below is
only the default list advertised through ``ModelProvider.models()``.  It was
checked against the official Gemini API models documentation on 2026-12-14 and
can be overridden with ``AGENT_CORE_GEMINI_MODELS`` / ``AGENT_CORE_MODEL``.
No request is ever silently redirected to a different model: the identifier
from the request is sent verbatim (after removing an optional ``models/``
resource prefix), and an unknown/unavailable model surfaces as an explicit
error.

Usage mapping: ``promptTokenCount`` becomes ``input_tokens`` and
``candidatesTokenCount + thoughtsTokenCount`` becomes ``output_tokens`` (the
Gemini API bills thinking tokens as output and reports them separately from
visible candidates, so summing keeps ``input + output`` aligned with
``totalTokenCount``).  Default pricing for verified Gemini models is supplied
by :data:`agent_core.providers.intelligence.DEFAULT_GEMINI_PRICING`; this
provider does not mutate ``estimated_cost_usd`` on raw responses.

API keys are read from the environment by configuration code
(``GEMINI_API_KEY`` or ``GEMINI_API_KEYS`` via
:func:`agent_core.providers.config.provider_configs_from_env`) and passed in;
single-key callers keep exact single-key behavior, while multi-key callers can
rotate across a :class:`~agent_core.providers.rate_limiter.KeyCooldownPool`
on HTTP 429/503, rate-limit, or unavailable errors without ever logging raw
API keys.  Tests use an injected deterministic transport (no network, no real
credentials).
"""

from __future__ import annotations

import http.client
import json
import math
import re
import time
from collections.abc import Iterator, Mapping, Sequence
from dataclasses import replace
from typing import Any

from ..errors import (
    ConfigError,
    ProviderAuthenticationError,
    ProviderError,
    ProviderInvalidRequestError,
    ProviderInvalidResponseError,
    ProviderRateLimitError,
    ProviderStreamError,
    ProviderTimeoutError,
    ProviderUnavailableError,
)
from ..observability.logging import JsonLogger
from ..observability.redaction import redact_text
from .base import (
    ModelCapabilities,
    ModelMessage,
    ModelRequest,
    ModelResponse,
    ModelSpec,
    ModelUsage,
    StreamChunk,
    ToolCallProposal,
)
from .http import HttpResponse, HttpTransport, UrllibTransport
from .rate_limiter import KeyCooldownPool, is_throttle_error

DEFAULT_BASE_URL = "https://generativelanguage.googleapis.com"
API_VERSION = "v1beta"
THINKING_LEVELS = frozenset({"minimal", "low", "medium", "high", "xhigh"})
_MAX_MODELS_PAGE_SIZE = 200

# Default catalogue verified 2026-12-14 against
# https://ai.google.dev/gemini-api/docs/models (Google AI Studio).  Override
# with AGENT_CORE_GEMINI_MODELS / AGENT_CORE_MODEL; nothing hardcodes a model
# into requests.
DEFAULT_GEMINI_MODELS: tuple[ModelSpec, ...] = (
    ModelSpec(
        name="gemini-4-hydrogen",
        description="Default general-purpose model: 1M-token context, 64K output cap.",
        capabilities=ModelCapabilities(
            max_context_tokens=1_048_576,
            max_output_tokens=65_536,
            streaming=True,
            structured_output=True,
            tool_calls=True,
        ),
    ),
    ModelSpec(
        name="gemini-4-carbon",
        description="Flagship reasoning model: 1M-token context, 32K non-streaming output cap.",
        capabilities=ModelCapabilities(
            max_context_tokens=1_048_576,
            max_output_tokens=32_768,
            streaming=True,
            structured_output=True,
            tool_calls=True,
        ),
    ),
    ModelSpec(
        name="gemini-4-neon",
        description="Frontier model with fast completion: 1M-token context, 64K output cap.",
        capabilities=ModelCapabilities(
            max_context_tokens=1_048_576,
            max_output_tokens=65_536,
            streaming=True,
            structured_output=True,
            tool_calls=True,
        ),
    ),
    ModelSpec(
        name="gemini-helium",
        description="General-purpose model: 1M-token context, 64K output cap.",
        capabilities=ModelCapabilities(
            max_context_tokens=1_048_576,
            max_output_tokens=65_536,
            streaming=True,
            structured_output=True,
            tool_calls=True,
        ),
    ),
    ModelSpec(
        name="gemini-3.5-flash-lite",
        description="Low-cost high-throughput model: 1M-token context, 64K output cap.",
        capabilities=ModelCapabilities(
            max_context_tokens=1_048_576,
            max_output_tokens=65_536,
            streaming=True,
            structured_output=True,
            tool_calls=True,
        ),
    ),
)

_FINISH_REASON_MAP = {
    "STOP": "stop",
    "MAX_TOKENS": "length",
    "SAFETY": "content_filter",
    "RECITATION": "content_filter",
    "BLOCKLIST": "content_filter",
    "PROHIBITED_CONTENT": "content_filter",
    "SPII": "content_filter",
    "IMAGE_SAFETY": "content_filter",
    "IMAGE_PROHIBITED_CONTENT": "content_filter",
    "IMAGE_RECITATION": "content_filter",
}

# Model ids are path segments in the endpoint URL; accept only the documented
# character set so a crafted identifier can never alter the request path.
_MODEL_NAME_RE = re.compile(r"^[A-Za-z0-9][A-Za-z0-9._-]{0,127}$")


def _as_int(value: Any) -> int:
    if isinstance(value, bool):
        return 0
    if isinstance(value, int):
        return max(0, value)
    try:
        return max(0, int(value))
    except (TypeError, ValueError):
        return 0


def _usage_from(raw: Any) -> ModelUsage:
    """Map Gemini ``usageMetadata`` to :class:`ModelUsage`.

    ``thoughtsTokenCount`` is folded into ``output_tokens`` because Gemini
    bills and reports thinking tokens as output; ``input + output`` then
    matches the API's ``totalTokenCount``.
    """
    if not isinstance(raw, Mapping):
        return ModelUsage()
    input_tokens = _as_int(raw.get("promptTokenCount"))
    output_tokens = _as_int(raw.get("candidatesTokenCount")) + _as_int(
        raw.get("thoughtsTokenCount")
    )
    return ModelUsage(input_tokens=input_tokens, output_tokens=output_tokens)


def _function_response_payload(content: str) -> dict[str, Any]:
    """Build the ``functionResponse.response`` object from a tool message body."""
    if content:
        try:
            parsed = json.loads(content)
        except (TypeError, json.JSONDecodeError):
            parsed = None
        if isinstance(parsed, dict):
            return parsed
    return {"output": content}


def _parts_from_candidate(candidate: Mapping[str, Any]) -> tuple[str, list[dict[str, Any]]]:
    """Extract visible text and function-call parts from one candidate."""
    content = candidate.get("content")
    if not isinstance(content, Mapping):
        return "", []
    parts = content.get("parts")
    if not isinstance(parts, list):
        return "", []
    texts: list[str] = []
    calls: list[dict[str, Any]] = []
    for part in parts:
        if not isinstance(part, Mapping):
            continue
        if part.get("thought") is True:
            # Thought summaries are not visible answer text.
            continue
        text = part.get("text")
        if isinstance(text, str) and text:
            texts.append(text)
        call = part.get("functionCall")
        if isinstance(call, Mapping):
            calls.append(dict(call))
    return "".join(texts), calls


def _proposal_from_call(call: Mapping[str, Any], position: int) -> ToolCallProposal:
    raw_args = call.get("args")
    arguments = dict(raw_args) if isinstance(raw_args, Mapping) else {}
    return ToolCallProposal(
        id=str(call.get("id") or f"call_{position}"),
        tool_name=str(call.get("name") or ""),
        arguments=arguments,
    )


def _tool_parameters_schema(schema: Mapping[str, Any]) -> dict[str, Any]:
    """Return a JSON Schema accepted by ``parametersJsonSchema``.

    Gemini requires an object-rooted schema; everything else (including
    ``additionalProperties``) is passed through untouched because
    ``parametersJsonSchema`` takes standard JSON Schema rather than the
    restricted OpenAPI subset of the legacy ``parameters`` field.
    """
    prepared = dict(schema)
    prepared.setdefault("type", "object")
    return prepared


def _has_tool_response(content: Mapping[str, Any]) -> bool:
    parts = content.get("parts")
    if not isinstance(parts, list) or not parts:
        return False
    last = parts[-1]
    return isinstance(last, Mapping) and "functionResponse" in last


def _take_pending_tool_name(pending: list[tuple[str | None, str]], message: ModelMessage) -> str:
    """Resolve the function name a ``tool`` message responds to."""
    if message.tool_call_id:
        for position, (call_id, name) in enumerate(pending):
            if call_id == message.tool_call_id:
                pending.pop(position)
                return name
    if pending:
        return pending.pop(0)[1]
    return message.name or "tool_response"


def _parse_retry_after(header_value: str | None) -> float | None:
    """Parse a numeric ``Retry-After`` header into a finite non-negative float."""
    if not header_value:
        return None
    try:
        parsed = float(header_value.strip())
    except ValueError:
        return None
    if not math.isfinite(parsed) or parsed < 0:
        return None
    return parsed


class GeminiProvider:
    """Google Gemini API provider implementing :class:`ModelProvider`."""

    kind = "gemini"

    def __init__(
        self,
        *,
        name: str = "gemini",
        api_key: str | None = None,
        base_url: str = DEFAULT_BASE_URL,
        transport: HttpTransport | None = None,
        models: tuple[ModelSpec, ...] | None = None,
        timeout_seconds: float = 30.0,
        thinking_level: str | None = None,
        logger: JsonLogger | None = None,
        api_keys: Sequence[str] | None = None,
        key_pool: KeyCooldownPool | None = None,
        key_cooldown_seconds: float = 30.0,
    ) -> None:
        if thinking_level is not None:
            normalized = thinking_level.strip().lower()
            if normalized not in THINKING_LEVELS:
                raise ConfigError(
                    "gemini thinking_level must be one of minimal, low, medium, high, xhigh",
                    details={"field": "thinking_level", "allowed": sorted(THINKING_LEVELS)},
                )
            thinking_level = normalized
        if (
            isinstance(key_cooldown_seconds, bool)
            or not isinstance(key_cooldown_seconds, int | float)
            or not math.isfinite(float(key_cooldown_seconds))
            or key_cooldown_seconds < 0
        ):
            raise ConfigError(
                "gemini key_cooldown_seconds must be a non-negative finite number",
                details={"field": "key_cooldown_seconds"},
            )
        cleaned_api_key = api_key.strip() if isinstance(api_key, str) else None
        if cleaned_api_key == "":
            cleaned_api_key = None

        cleaned_api_keys: list[str] = []
        seen_keys: set[str] = set()
        for raw_key in api_keys or ():
            if isinstance(raw_key, str):
                candidate = raw_key.strip()
                if candidate and candidate not in seen_keys:
                    seen_keys.add(candidate)
                    cleaned_api_keys.append(candidate)

        self.name = name
        if key_pool is not None:
            self._key_pool: KeyCooldownPool | None = key_pool
            if cleaned_api_key is not None:
                self._api_key: str | None = cleaned_api_key
            elif cleaned_api_keys:
                self._api_key = cleaned_api_keys[0]
            else:
                self._api_key = None
        elif cleaned_api_keys:
            self._key_pool = KeyCooldownPool(
                cleaned_api_keys,
                default_cooldown_seconds=float(key_cooldown_seconds),
            )
            self._api_key = cleaned_api_key if cleaned_api_key is not None else cleaned_api_keys[0]
        else:
            # Single-key mode: 100% backwards-compatible when only api_key is provided.
            self._key_pool = None
            self._api_key = cleaned_api_key
        self._key_cooldown_seconds = float(key_cooldown_seconds)
        self._base_url = base_url.rstrip("/")
        self._transport: HttpTransport = transport or UrllibTransport()
        self._models = models if models is not None else DEFAULT_GEMINI_MODELS
        self._timeout = timeout_seconds
        self._thinking_level = thinking_level
        self._log = logger

    # -- ModelProvider ------------------------------------------------------
    def models(self) -> tuple[ModelSpec, ...]:
        return self._models

    def capabilities(self, model: str) -> ModelCapabilities | None:
        for spec in self._models:
            if spec.name == model:
                return spec.capabilities
        return None

    @property
    def key_pool(self) -> KeyCooldownPool | None:
        """The configured key cooldown pool, or ``None`` in single-key mode."""
        return self._key_pool

    @property
    def has_credentials(self) -> bool:
        """True when at least one API key is configured (single key or key pool)."""
        if self._key_pool is not None and len(self._key_pool) > 0:
            return True
        return bool(self._api_key)

    def key_pool_snapshot(self) -> list[dict[str, Any]] | None:
        """Redacted status snapshot of the configured key pool, if any."""
        return self._key_pool.snapshot() if self._key_pool is not None else None

    # -- wire helpers -------------------------------------------------------
    def _headers(self, *, api_key: str | None = None) -> dict[str, str]:
        secret = api_key if api_key is not None else self._api_key
        if not secret:
            raise ProviderAuthenticationError(
                "gemini provider has no API key configured",
                provider=self.name,
                cause="missing_credentials",
            )
        return {
            "x-goog-api-key": secret,
            "content-type": "application/json",
            "accept": "application/json",
        }

    def _acquire_attempt_key(self) -> tuple[int | None, str]:
        """Acquire the API key for the next attempt."""
        if self._key_pool is None:
            if not self._api_key:
                raise ProviderAuthenticationError(
                    "gemini provider has no API key configured",
                    provider=self.name,
                    cause="missing_credentials",
                )
            return None, self._api_key
        acquired = self._key_pool.acquire()
        if acquired is None:
            soonest = self._key_pool.soonest_available_in()
            retry_after = soonest if soonest > 0 else None
            raise ProviderRateLimitError(
                "all gemini API keys are currently cooling down",
                provider=self.name,
                upstream_status=429,
                retry_after_seconds=retry_after,
                cause="all_keys_cooling_down",
            )
        return acquired

    def _record_key_cooldown(
        self,
        *,
        key_index: int,
        err: ProviderError,
        model: str | None = None,
        request_id: str | None = None,
    ) -> None:
        if self._key_pool is None:
            return
        cooldown_seconds = self._key_pool.mark_cooldown(
            key_index,
            retry_after_seconds=err.retry_after_seconds,
        )
        if self._log is not None:
            snapshot = self._key_pool.snapshot()
            key_label = (
                snapshot[key_index]["label"]
                if 0 <= key_index < len(snapshot)
                else f"key#{key_index + 1}"
            )
            self._log.warning(
                "provider.key_cooldown",
                provider=self.name,
                model=model,
                request_id=request_id,
                key_index=key_index,
                key_label=key_label,
                error_code=err.code,
                upstream_status=err.upstream_status,
                cooldown_seconds=cooldown_seconds,
            )

    def _resolve_model(self, request: ModelRequest) -> str:
        if request.model:
            return request.model
        if self._models:
            return self._models[0].name
        raise ProviderInvalidRequestError(
            "gemini provider has no default model configured",
            provider=self.name,
            cause="missing_model",
        )

    def _model_path(self, model: str) -> str:
        cleaned = model[len("models/") :] if model.startswith("models/") else model
        if not _MODEL_NAME_RE.match(cleaned):
            raise ProviderInvalidRequestError(
                "invalid gemini model identifier",
                provider=self.name,
                cause="invalid_model_name",
            )
        return cleaned

    def _url(self, model: str, *, stream: bool) -> str:
        path_model = self._model_path(model)
        method = "streamGenerateContent?alt=sse" if stream else "generateContent"
        return f"{self._base_url}/{API_VERSION}/models/{path_model}:{method}"

    def _timeout_for(self, request: ModelRequest) -> float:
        return request.timeout_seconds if request.timeout_seconds else self._timeout

    def _log_request(
        self,
        request: ModelRequest,
        *,
        model: str,
        max_output_tokens: int,
        stream: bool,
    ) -> None:
        if self._log is None:
            return
        self._log.debug(
            "provider.request",
            provider=self.name,
            model=model,
            request_id=request.request_id,
            message_count=len(request.messages),
            tool_count=len(request.tools),
            max_output_tokens=max_output_tokens,
            stream=stream,
        )

    # -- payload construction -------------------------------------------------
    def _build_contents(self, request: ModelRequest) -> list[dict[str, Any]]:
        contents: list[dict[str, Any]] = []
        pending_calls: list[tuple[str | None, str]] = []
        for message in request.messages:
            if message.role == "assistant":
                parts: list[dict[str, Any]] = []
                if message.content:
                    parts.append({"text": message.content})
                for call in message.tool_calls:
                    parts.append(
                        {"functionCall": {"name": call.tool_name, "args": dict(call.arguments)}}
                    )
                if not parts:
                    parts.append({"text": ""})
                contents.append({"role": "model", "parts": parts})
                pending_calls = [(call.id, call.tool_name) for call in message.tool_calls]
            elif message.role == "tool":
                name = _take_pending_tool_name(pending_calls, message)
                part = {
                    "functionResponse": {
                        "name": name,
                        "response": _function_response_payload(message.content),
                    }
                }
                if (
                    contents
                    and contents[-1].get("role") == "user"
                    and _has_tool_response(contents[-1])
                ):
                    contents[-1]["parts"].append(part)
                else:
                    contents.append({"role": "user", "parts": [part]})
            else:
                contents.append({"role": "user", "parts": [{"text": message.content or ""}]})
                pending_calls = []
        if not contents:
            contents.append({"role": "user", "parts": [{"text": ""}]})
        return contents

    def _build_payload(self, request: ModelRequest, model: str) -> dict[str, Any]:
        generation: dict[str, Any] = {"maxOutputTokens": request.max_output_tokens}
        if request.temperature is not None:
            generation["temperature"] = request.temperature
        if self._thinking_level:
            generation["thinkingConfig"] = {"thinkingLevel": self._thinking_level}
        if request.response_format:
            schema = request.response_format.get("json_schema")
            if isinstance(schema, dict):
                generation["responseMimeType"] = "application/json"
                generation["responseJsonSchema"] = schema
        payload: dict[str, Any] = {
            "contents": self._build_contents(request),
            "generationConfig": generation,
        }
        if request.system:
            payload["systemInstruction"] = {"parts": [{"text": request.system}]}
        if request.tools:
            payload["tools"] = [
                {
                    "functionDeclarations": [
                        {
                            "name": tool.name,
                            "description": tool.description,
                            "parametersJsonSchema": _tool_parameters_schema(tool.input_schema),
                        }
                        for tool in request.tools
                    ]
                }
            ]
        return payload

    # -- response normalization ----------------------------------------------
    def _parse_response(self, response: ModelResponse, data: Mapping[str, Any]) -> ModelResponse:
        candidates = data.get("candidates")
        feedback = data.get("promptFeedback")
        block_reason = feedback.get("blockReason") if isinstance(feedback, Mapping) else None
        content_parts: list[str] = []
        proposals: list[ToolCallProposal] = []
        finish_reason = "stop"
        if candidates is None:
            if block_reason:
                candidates = []
            else:
                raise ProviderInvalidResponseError(
                    "provider response has no candidates array",
                    provider=self.name,
                    cause="missing_content",
                )
        if not isinstance(candidates, list):
            raise ProviderInvalidResponseError(
                "provider response candidates is not an array",
                provider=self.name,
                cause="invalid_shape",
            )
        if candidates:
            candidate = candidates[0]
            if not isinstance(candidate, Mapping):
                raise ProviderInvalidResponseError(
                    "provider response candidate is not an object",
                    provider=self.name,
                    cause="invalid_shape",
                )
            text, calls = _parts_from_candidate(candidate)
            if text:
                content_parts.append(text)
            for position, call in enumerate(calls):
                proposals.append(_proposal_from_call(call, position))
            finish_reason = _FINISH_REASON_MAP.get(str(candidate.get("finishReason") or ""), "stop")
        elif isinstance(feedback, Mapping):
            # The prompt was blocked/filtered and no candidate was produced.
            finish_reason = "content_filter"
        else:
            raise ProviderInvalidResponseError(
                "provider returned no candidates",
                provider=self.name,
                cause="empty_candidates",
            )
        if proposals and finish_reason == "stop":
            finish_reason = "tool_calls"
        usage = _usage_from(data.get("usageMetadata"))
        provider_request_id = data.get("responseId")
        metadata: dict[str, Any] = {}
        model_version = data.get("modelVersion")
        if isinstance(model_version, str) and model_version:
            metadata["model_version"] = model_version
        return replace(
            response,
            content="".join(content_parts),
            tool_call_proposals=tuple(proposals),
            finish_reason=finish_reason,
            usage=usage,
            provider_request_id=str(provider_request_id) if provider_request_id else None,
            metadata=metadata,
        )

    # -- error normalization ---------------------------------------------------
    def _sanitize(self, message: str, *, api_key: str | None = None) -> str:
        text = message
        secrets = [secret for secret in (self._api_key, api_key) if secret and len(secret) >= 4]
        for secret in sorted(set(secrets), key=len, reverse=True):
            text = text.replace(secret, "[redacted]")
        if self._key_pool is not None:
            text = self._key_pool.redact(text)
        return redact_text(text)[:300]

    def _normalized_error(
        self,
        *,
        http_status: int | None,
        error: Any,
        retry_after: float | None = None,
        api_key: str | None = None,
    ) -> ProviderError:
        upstream_code: str | None = None
        message = ""
        if isinstance(error, Mapping):
            raw_code = error.get("status") or error.get("code")
            upstream_code = str(raw_code) if raw_code not in (None, "") else None
            message = str(error.get("message") or "")
        elif isinstance(error, str):
            message = error
        if upstream_code is not None:
            upstream_code = self._sanitize(upstream_code, api_key=api_key)
        if message:
            cause = self._sanitize(message, api_key=api_key)
        elif http_status is not None:
            cause = f"http_{http_status}"
        else:
            cause = "provider_error"
        code = (upstream_code or "").upper()
        lowered = message.lower()
        auth_hint = (
            "api key not valid" in lowered
            or "api_key_invalid" in lowered
            or "api key expired" in lowered
            or "invalid api key" in lowered
        )
        common: dict[str, Any] = {
            "provider": self.name,
            "upstream_code": upstream_code,
            "upstream_status": http_status,
            "retry_after_seconds": retry_after,
            "cause": cause,
        }
        if (
            http_status in (401, 403)
            or code in ("UNAUTHENTICATED", "PERMISSION_DENIED")
            or auth_hint
        ):
            return ProviderAuthenticationError("provider rejected the credentials", **common)
        if http_status == 429 or code == "RESOURCE_EXHAUSTED":
            return ProviderRateLimitError("provider rate limit exceeded", **common)
        if http_status in (408, 504) or code == "DEADLINE_EXCEEDED":
            return ProviderTimeoutError("provider timed out", **common)
        if (http_status is not None and 500 <= http_status < 600) or code in (
            "UNAVAILABLE",
            "INTERNAL",
        ):
            return ProviderUnavailableError("provider is unavailable", **common)
        if http_status in (400, 404, 422) or code in (
            "INVALID_ARGUMENT",
            "FAILED_PRECONDITION",
            "OUT_OF_RANGE",
            "NOT_FOUND",
        ):
            return ProviderInvalidRequestError("provider rejected the request", **common)
        return ProviderError("provider returned an unexpected error", **common)

    def _error_for_response(
        self, response: HttpResponse, *, api_key: str | None = None
    ) -> ProviderError:
        retry_after = _parse_retry_after(response.header("retry-after"))
        try:
            body: Any = response.json()
        except ValueError:
            body = None
        error: Any = None
        if isinstance(body, Mapping):
            error = body.get("error")
        return self._normalized_error(
            http_status=response.status,
            error=error,
            retry_after=retry_after,
            api_key=api_key,
        )

    def _raise_for_response(self, response: HttpResponse, *, api_key: str | None = None) -> None:
        if 200 <= response.status < 300:
            return
        raise self._error_for_response(response, api_key=api_key)

    def _sanitize_provider_error(
        self, exc: ProviderError, *, api_key: str | None = None
    ) -> ProviderError:
        message = self._sanitize(exc.message, api_key=api_key)
        details = dict(exc.details)
        details["provider"] = self.name
        if isinstance(details.get("cause"), str):
            details["cause"] = self._sanitize(details["cause"], api_key=api_key)
        replacement = type(exc)(message)
        replacement.details = details
        replacement.provider = self.name
        replacement.upstream_status = exc.upstream_status
        replacement.retry_after_seconds = exc.retry_after_seconds
        return replacement

    # -- generate ------------------------------------------------------------
    def generate(self, request: ModelRequest) -> ModelResponse:
        model = self._resolve_model(request)
        url = self._url(model, stream=False)
        payload = self._build_payload(request, model)
        encoded_body = json.dumps(payload).encode("utf-8")
        timeout = self._timeout_for(request)
        self._log_request(
            request,
            model=model,
            max_output_tokens=request.max_output_tokens,
            stream=False,
        )
        max_attempts = len(self._key_pool) if self._key_pool is not None else 1
        last_error: ProviderError | None = None

        for _attempt in range(max_attempts):
            key_index, api_key = self._acquire_attempt_key()
            headers = self._headers(api_key=api_key)
            started = time.perf_counter()
            try:
                response = self._transport.request(
                    "POST",
                    url,
                    headers=headers,
                    body=encoded_body,
                    timeout_seconds=timeout,
                )
            except ProviderError as exc:
                err = self._sanitize_provider_error(exc, api_key=api_key)
                if self._key_pool is not None and key_index is not None and is_throttle_error(err):
                    self._record_key_cooldown(
                        key_index=key_index,
                        err=err,
                        model=model,
                        request_id=request.request_id,
                    )
                    last_error = err
                    continue
                raise err from exc

            latency_ms = (time.perf_counter() - started) * 1000.0
            if not (200 <= response.status < 300):
                err = self._error_for_response(response, api_key=api_key)
                if self._key_pool is not None and key_index is not None and is_throttle_error(err):
                    self._record_key_cooldown(
                        key_index=key_index,
                        err=err,
                        model=model,
                        request_id=request.request_id,
                    )
                    last_error = err
                    continue
                raise err

            try:
                data = response.json()
            except ValueError as exc:
                raise ProviderInvalidResponseError(
                    "provider response is not valid JSON",
                    provider=self.name,
                    cause="invalid_json",
                ) from exc
            if not isinstance(data, Mapping):
                raise ProviderInvalidResponseError(
                    "provider response is not a JSON object",
                    provider=self.name,
                    cause="invalid_shape",
                )
            base = ModelResponse(
                request_id=request.request_id,
                provider=self.name,
                model=model,
                content="",
                latency_ms=latency_ms,
            )
            parsed_response = self._parse_response(base, data)
            if self._key_pool is not None and key_index is not None:
                self._key_pool.mark_success(key_index)
            return parsed_response

        assert last_error is not None
        raise last_error

    def _with_provider(self, exc: ProviderError) -> ProviderError:
        return self._sanitize_provider_error(exc)

    # -- streaming -----------------------------------------------------------
    def stream(self, request: ModelRequest) -> Iterator[StreamChunk]:
        model = self._resolve_model(request)
        url = self._url(model, stream=True)
        payload = self._build_payload(request, model)
        encoded_body = json.dumps(payload).encode("utf-8")
        timeout = self._timeout_for(request)
        self._log_request(
            request,
            model=model,
            max_output_tokens=request.max_output_tokens,
            stream=True,
        )
        max_attempts = len(self._key_pool) if self._key_pool is not None else 1
        last_error: ProviderError | None = None

        for _attempt in range(max_attempts):
            key_index, api_key = self._acquire_attempt_key()
            headers = self._headers(api_key=api_key)
            headers["accept"] = "text/event-stream"
            started = time.perf_counter()
            try:
                stream_cm = self._transport.stream_lines(
                    "POST",
                    url,
                    headers=headers,
                    body=encoded_body,
                    timeout_seconds=timeout,
                )
            except ProviderError as exc:
                err = self._sanitize_provider_error(exc, api_key=api_key)
                if self._key_pool is not None and key_index is not None and is_throttle_error(err):
                    self._record_key_cooldown(
                        key_index=key_index,
                        err=err,
                        model=model,
                        request_id=request.request_id,
                    )
                    last_error = err
                    continue
                raise err from exc

            with stream_cm as stream:
                status = stream.status() if hasattr(stream, "status") else 200
                if status != 200:
                    body_bytes = stream.body() if hasattr(stream, "body") else b""
                    raw_headers = stream.headers() if hasattr(stream, "headers") else {}
                    error_response = HttpResponse(
                        status=status,
                        headers=dict(raw_headers) if isinstance(raw_headers, Mapping) else {},
                        body=body_bytes,
                    )
                    err = self._error_for_response(error_response, api_key=api_key)
                    if (
                        self._key_pool is not None
                        and key_index is not None
                        and is_throttle_error(err)
                    ):
                        self._record_key_cooldown(
                            key_index=key_index,
                            err=err,
                            model=model,
                            request_id=request.request_id,
                        )
                        last_error = err
                        continue
                    raise err

                emitted_any = False
                completed = False
                try:
                    for chunk in self._iter_sse(stream, request, model, started, api_key=api_key):
                        if chunk.done:
                            completed = True
                            yield chunk
                            break
                        if chunk.delta:
                            emitted_any = True
                            yield chunk
                except ProviderError as exc:
                    err = self._sanitize_provider_error(exc, api_key=api_key)
                    if emitted_any or isinstance(err, ProviderStreamError):
                        raise ProviderStreamError(
                            "provider stream was interrupted after partial output",
                            provider=self.name,
                            upstream_code=err.details.get("upstream_code"),
                            upstream_status=err.upstream_status,
                            cause=err.message,
                        ) from exc
                    if (
                        self._key_pool is not None
                        and key_index is not None
                        and is_throttle_error(err)
                    ):
                        self._record_key_cooldown(
                            key_index=key_index,
                            err=err,
                            model=model,
                            request_id=request.request_id,
                        )
                        last_error = err
                        continue
                    raise err from exc
                except (OSError, http.client.HTTPException) as exc:
                    # A socket reset / truncated chunked body can surface from the
                    # HTTP layer without going through the transport's own
                    # normalization.  Never let it escape raw: partial output is
                    # reported as a stream interruption, not silently completed.
                    cause = f"read_error: {type(exc).__name__}"
                    if emitted_any:
                        raise ProviderStreamError(
                            "provider stream was interrupted after partial output",
                            provider=self.name,
                            cause=cause,
                        ) from exc
                    raise ProviderUnavailableError(
                        "provider stream failed before any output",
                        provider=self.name,
                        cause=cause,
                    ) from exc
                if completed and self._key_pool is not None and key_index is not None:
                    self._key_pool.mark_success(key_index)
                return

        assert last_error is not None
        raise last_error

    def _iter_sse(
        self,
        stream: Any,
        request: ModelRequest,
        model: str,
        started: float,
        *,
        api_key: str | None = None,
    ) -> Iterator[StreamChunk]:
        content_parts: list[str] = []
        proposals: list[ToolCallProposal] = []
        finish_reason = "stop"
        usage = ModelUsage()
        provider_request_id: str | None = None
        model_version: str | None = None
        index = 0
        for raw_line in stream:
            line = raw_line.strip()
            if not line or not line.startswith("data:"):
                continue
            data_str = line[len("data:") :].strip()
            if not data_str:
                continue
            if data_str == "[DONE]":
                # Gemini SSE ends at EOF; tolerate a [DONE] sentinel if a proxy adds one.
                break
            try:
                event = json.loads(data_str)
            except json.JSONDecodeError:
                continue
            if not isinstance(event, Mapping):
                continue
            if event.get("error") is not None:
                raise self._normalized_error(
                    http_status=None, error=event.get("error"), api_key=api_key
                )
            candidates = event.get("candidates")
            if isinstance(candidates, list) and candidates and isinstance(candidates[0], Mapping):
                candidate = candidates[0]
                text, calls = _parts_from_candidate(candidate)
                if text:
                    content_parts.append(text)
                    yield StreamChunk(delta=text, index=index)
                    index += 1
                for call in calls:
                    proposals.append(_proposal_from_call(call, len(proposals)))
                reason = candidate.get("finishReason")
                if reason:
                    finish_reason = _FINISH_REASON_MAP.get(str(reason), "stop")
            raw_usage = event.get("usageMetadata")
            if isinstance(raw_usage, Mapping):
                usage = _usage_from(raw_usage)
            response_id = event.get("responseId")
            if isinstance(response_id, str) and response_id:
                provider_request_id = response_id
            version = event.get("modelVersion")
            if isinstance(version, str) and version:
                model_version = version
        if proposals and finish_reason == "stop":
            finish_reason = "tool_calls"
        metadata: dict[str, Any] = {}
        if model_version:
            metadata["model_version"] = model_version
        latency_ms = (time.perf_counter() - started) * 1000.0
        final = ModelResponse(
            request_id=request.request_id,
            provider=self.name,
            model=model,
            content="".join(content_parts),
            tool_call_proposals=tuple(proposals),
            finish_reason=finish_reason,
            usage=usage,
            provider_request_id=provider_request_id,
            latency_ms=latency_ms,
            streamed=True,
            metadata=metadata,
        )
        yield StreamChunk(delta="", index=index, done=True, response=final)

    # -- model discovery -----------------------------------------------------
    def available_model_names(self, *, timeout_seconds: float | None = None) -> tuple[str, ...]:
        """Return model ids reported by the provider's model list endpoint.

        Uses a single bounded, read-only request (``GET /v1beta/models``) that
        consumes no model tokens.  The identifier from each ``models/{id}``
        resource name is returned without the ``models/`` prefix.
        """
        timeout = timeout_seconds if timeout_seconds else self._timeout
        url = f"{self._base_url}/{API_VERSION}/models?pageSize={_MAX_MODELS_PAGE_SIZE}"
        max_attempts = len(self._key_pool) if self._key_pool is not None else 1
        last_error: ProviderError | None = None
        response: HttpResponse | None = None

        for _attempt in range(max_attempts):
            key_index, api_key = self._acquire_attempt_key()
            headers = self._headers(api_key=api_key)
            try:
                attempt_response = self._transport.request(
                    "GET", url, headers=headers, body=None, timeout_seconds=timeout
                )
            except ProviderError as exc:
                err = self._sanitize_provider_error(exc, api_key=api_key)
                if self._key_pool is not None and key_index is not None and is_throttle_error(err):
                    self._record_key_cooldown(key_index=key_index, err=err, model="models.list")
                    last_error = err
                    continue
                raise err from exc

            if not (200 <= attempt_response.status < 300):
                err = self._error_for_response(attempt_response, api_key=api_key)
                if self._key_pool is not None and key_index is not None and is_throttle_error(err):
                    self._record_key_cooldown(key_index=key_index, err=err, model="models.list")
                    last_error = err
                    continue
                raise err

            response = attempt_response
            if self._key_pool is not None and key_index is not None:
                self._key_pool.mark_success(key_index)
            break

        if response is None:
            assert last_error is not None
            raise last_error

        try:
            data = response.json()
        except ValueError as exc:
            raise ProviderInvalidResponseError(
                "provider response is not valid JSON",
                provider=self.name,
                cause="invalid_json",
            ) from exc
        if not isinstance(data, Mapping):
            raise ProviderInvalidResponseError(
                "provider response is not a JSON object",
                provider=self.name,
                cause="invalid_shape",
            )
        entries = data.get("models")
        if not isinstance(entries, list):
            raise ProviderInvalidResponseError(
                "provider response has no models array",
                provider=self.name,
                cause="missing_content",
            )
        names: list[str] = []
        for entry in entries:
            if not isinstance(entry, Mapping):
                continue
            raw_name = entry.get("name")
            if not isinstance(raw_name, str) or not raw_name:
                continue
            cleaned = raw_name[len("models/") :] if raw_name.startswith("models/") else raw_name
            if cleaned and cleaned not in names:
                names.append(cleaned)
        return tuple(names)


__all__ = [
    "API_VERSION",
    "DEFAULT_BASE_URL",
    "DEFAULT_GEMINI_MODELS",
    "THINKING_LEVELS",
    "GeminiProvider",
]
