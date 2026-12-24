"""Environment configuration tests: Settings, provider configs, fallback parsing."""

from __future__ import annotations

from pathlib import Path

import pytest

from agent_core.bootstrap import build_container, build_provider_from_config
from agent_core.config import Settings
from agent_core.context.tokens import TruncationStrategy
from agent_core.errors import ConfigError
from agent_core.providers.anthropic import AnthropicProvider
from agent_core.providers.config import (
    ProviderConfig,
    provider_configs_from_env,
    validate_provider_config,
)
from agent_core.providers.mock import MockProvider

# Well-formed but fake credentials: the format check that runs at startup must
# accept these (it only looks at the shape, never at authenticity).
FAKE_ANTHROPIC_KEY = "sk-ant-test-only-not-a-real-key-000000"
FAKE_GEMINI_KEY = "AIzaSyTestOnlyNotARealKey0000000000000000"
FAKE_GEMINI_AUTH_KEY = "AQ.TestOnlyNotARealAuthKey000000"


class TestSettingsModelConfiguration:
    def test_defaults_are_installable_and_backward_compatible(self, tmp_path: Path) -> None:
        settings = Settings(db_path=str(tmp_path / "db.sqlite"))
        assert settings.model_provider is None
        assert settings.model is None
        assert settings.model_fallbacks == ""
        assert settings.model_timeout_seconds == 30.0
        assert settings.model_max_retries == 2
        assert settings.model_streaming is False
        assert settings.model_max_output_tokens == 1024
        assert settings.context_max_tokens == 8000
        assert settings.context_truncation == "drop_oldest"

    def test_from_env_reads_model_settings(self, tmp_path: Path) -> None:
        env = {
            "AGENT_CORE_DB_PATH": str(tmp_path / "x.db"),
            "AGENT_CORE_API_TOKEN": "t",
            "AGENT_CORE_OPERATOR_KEY": "o",
            "AGENT_CORE_MODEL_PROVIDER": "anthropic",
            "AGENT_CORE_MODEL": "claude-sonnet-5-5",
            "AGENT_CORE_PROVIDER_FALLBACKS": "mock:mock-fast, backup:backup-model",
            "AGENT_CORE_MODEL_TIMEOUT_SECONDS": "12.5",
            "AGENT_CORE_MODEL_MAX_RETRIES": "4",
            "AGENT_CORE_MODEL_RETRY_BASE_DELAY_SECONDS": "0.5",
            "AGENT_CORE_MODEL_STREAMING": "true",
            "AGENT_CORE_MODEL_MAX_OUTPUT_TOKENS": "2048",
            "AGENT_CORE_CONTEXT_MAX_TOKENS": "16000",
            "AGENT_CORE_CONTEXT_TRUNCATION": "error",
        }
        settings = Settings.from_env(env)
        assert settings.model_provider == "anthropic"
        assert settings.model == "claude-sonnet-5-5"
        assert settings.model_fallbacks == "mock:mock-fast, backup:backup-model"
        assert settings.model_timeout_seconds == 12.5
        assert settings.model_max_retries == 4
        assert settings.model_retry_base_delay_seconds == 0.5
        assert settings.model_streaming is True
        assert settings.model_max_output_tokens == 2048
        assert settings.context_max_tokens == 16000
        assert settings.context_truncation == "error"

    def test_memory_embedding_configuration_values(self) -> None:
        Settings(embedding_provider="deterministic_hash").validate()
        Settings(embedding_provider="none").validate()
        for provider in ("neural", "unknown", ""):
            with pytest.raises(ConfigError, match="AGENT_CORE_EMBEDDING_PROVIDER"):
                Settings(embedding_provider=provider).validate()

    @pytest.mark.parametrize("weight", [float("nan"), float("inf"), -0.1, 1.1, True])
    def test_hybrid_memory_semantic_weight_must_be_finite_and_bounded(self, weight: float) -> None:
        with pytest.raises(ConfigError, match="AGENT_CORE_HYBRID_MEMORY_SEMANTIC_WEIGHT"):
            Settings(hybrid_memory_semantic_weight=weight).validate()

    def test_public_dict_contains_no_secrets(self, tmp_path: Path) -> None:
        settings = Settings(
            db_path=str(tmp_path / "db.sqlite"),
            api_token="super-api-token",
            operator_key="super-operator-key",
        )
        dumped = str(settings.to_public_dict())
        assert "super-api-token" not in dumped
        assert "super-operator-key" not in dumped
        assert settings.to_public_dict()["model"]["default_provider"] is None

    @pytest.mark.parametrize(
        "env_overrides",
        [
            {"AGENT_CORE_MODEL_TIMEOUT_SECONDS": "0"},
            {"AGENT_CORE_MODEL_TIMEOUT_SECONDS": "-1"},
            {"AGENT_CORE_MODEL_TIMEOUT_SECONDS": "601"},
            {"AGENT_CORE_MODEL_MAX_RETRIES": "-1"},
            {"AGENT_CORE_MODEL_MAX_RETRIES": "11"},
            {"AGENT_CORE_MODEL_RETRY_BASE_DELAY_SECONDS": "-0.1"},
            {"AGENT_CORE_MODEL_MAX_OUTPUT_TOKENS": "0"},
            {"AGENT_CORE_MODEL_MAX_OUTPUT_TOKENS": "32001"},
            {"AGENT_CORE_CONTEXT_MAX_TOKENS": "10"},
            {"AGENT_CORE_CONTEXT_TRUNCATION": "summarize"},
            {"AGENT_CORE_PROVIDER_FALLBACKS": "not-a-pair"},
            {"AGENT_CORE_MODEL_STREAMING": "maybe"},
        ],
    )
    def test_invalid_configuration_raises_config_error(
        self, tmp_path: Path, env_overrides: dict[str, str]
    ) -> None:
        env = {
            "AGENT_CORE_DB_PATH": str(tmp_path / "db.sqlite"),
            "AGENT_CORE_API_TOKEN": "t",
            "AGENT_CORE_OPERATOR_KEY": "o",
        }
        env.update(env_overrides)
        with pytest.raises(ConfigError):
            Settings.from_env(env)


class TestProviderConfigFromEnv:
    def test_mock_provider_registered_by_default(self) -> None:
        configs = provider_configs_from_env({})
        assert [c.name for c in configs] == ["mock"]
        assert configs[0].kind == "mock"

    def test_anthropic_configured_when_api_key_present(self) -> None:
        configs = provider_configs_from_env(
            {
                "AGENT_CORE_ANTHROPIC_API_KEY": FAKE_ANTHROPIC_KEY,
                "AGENT_CORE_ANTHROPIC_MODELS": "claude-sonnet-5-5,claude-haiku-4-5",
                "AGENT_CORE_MODEL_PROVIDER": "anthropic",
                "AGENT_CORE_MODEL": "claude-sonnet-5-5",
            }
        )
        assert [c.name for c in configs] == ["anthropic"]
        anthropic = configs[0]
        assert anthropic.kind == "anthropic"
        assert anthropic.api_key == FAKE_ANTHROPIC_KEY
        assert anthropic.base_url == "https://api.anthropic.com"
        assert anthropic.default_model == "claude-sonnet-5-5"
        assert anthropic.extra["models"] == ["claude-sonnet-5-5", "claude-haiku-4-5"]
        public = anthropic.to_public_dict()
        assert FAKE_ANTHROPIC_KEY not in str(public)
        assert public["api_key_configured"] is True

    def test_anthropic_disabled_flag(self) -> None:
        configs = provider_configs_from_env(
            {
                "AGENT_CORE_ANTHROPIC_API_KEY": FAKE_ANTHROPIC_KEY,
                "AGENT_CORE_ANTHROPIC_ENABLED": "false",
            }
        )
        assert configs[0].enabled is False

    def test_mock_and_anthropic_can_coexist(self) -> None:
        configs = provider_configs_from_env(
            {
                "AGENT_CORE_ANTHROPIC_API_KEY": FAKE_ANTHROPIC_KEY,
                "AGENT_CORE_MOCK_PROVIDERS": "mock, mock2",
            }
        )
        assert [c.name for c in configs] == ["anthropic", "mock", "mock2"]

    def test_custom_anthropic_base_url(self) -> None:
        configs = provider_configs_from_env(
            {
                "AGENT_CORE_ANTHROPIC_API_KEY": FAKE_ANTHROPIC_KEY,
                "AGENT_CORE_ANTHROPIC_BASE_URL": "https://proxy.internal.example",
            }
        )
        assert configs[0].base_url == "https://proxy.internal.example"

    def test_invalid_env_number_raises_config_error(self) -> None:
        with pytest.raises(ConfigError):
            provider_configs_from_env({"AGENT_CORE_MODEL_TIMEOUT_SECONDS": "soon"})
        with pytest.raises(ConfigError):
            provider_configs_from_env({"AGENT_CORE_MODEL_MAX_RETRIES": "many"})

    def test_invalid_base_url_raises_config_error(self) -> None:
        with pytest.raises(ConfigError):
            provider_configs_from_env(
                {
                    "AGENT_CORE_ANTHROPIC_API_KEY": FAKE_ANTHROPIC_KEY,
                    "AGENT_CORE_ANTHROPIC_BASE_URL": "not-a-url",
                }
            )

    def test_validate_provider_config_rejects_unknown_kind(self) -> None:
        with pytest.raises(ConfigError):
            validate_provider_config(ProviderConfig(name="x", kind="openai"))

    def test_build_provider_from_config(self) -> None:
        mock_provider = build_provider_from_config(ProviderConfig(name="m", kind="mock"))
        assert isinstance(mock_provider, MockProvider)
        anthropic_provider = build_provider_from_config(
            ProviderConfig(
                name="anthropic",
                kind="anthropic",
                api_key=FAKE_ANTHROPIC_KEY,
                base_url="https://api.anthropic.com",
                extra={"models": ["claude-sonnet-5-5", "claude-custom-1"]},
            )
        )
        assert isinstance(anthropic_provider, AnthropicProvider)
        model_names = [m.name for m in anthropic_provider.models()]
        assert model_names == ["claude-sonnet-5-5", "claude-custom-1"]


class TestContainerProviderWiring:
    def test_container_builds_providers_from_env(self, tmp_path: Path) -> None:
        settings = Settings(
            db_path=str(tmp_path / "c.db"),
            api_token="t",
            operator_key="o",
            log_level="ERROR",
            model_provider="mock",
            model="mock-fast",
        )
        c = build_container(settings, env={"AGENT_CORE_MOCK_PROVIDERS": "mock"})
        try:
            assert c.providers is not None
            assert c.providers.names() == ["mock"]
            assert c.router is not None
            assert c.router.defaults == ("mock", "mock-fast")
            assert c.conversation is not None
            assert c.proposals is not None
            assert c.model_runner is not None
            assert c.model_context_builder is not None
        finally:
            c.close()

    def test_container_fails_on_invalid_provider_env(self, tmp_path: Path) -> None:
        settings = Settings(
            db_path=str(tmp_path / "c.db"),
            api_token="t",
            operator_key="o",
            log_level="ERROR",
        )
        with pytest.raises(ConfigError):
            build_container(settings, env={"AGENT_CORE_MODEL_TIMEOUT_SECONDS": "nan-time"})

    def test_anthropic_env_builds_anthropic_provider_in_container(self, tmp_path: Path) -> None:
        settings = Settings(
            db_path=str(tmp_path / "c.db"),
            api_token="t",
            operator_key="o",
            log_level="ERROR",
            model_provider="anthropic",
            model="claude-sonnet-5-5",
        )
        c = build_container(
            settings,
            env={"AGENT_CORE_ANTHROPIC_API_KEY": FAKE_ANTHROPIC_KEY},
        )
        try:
            assert c.providers is not None
            assert c.providers.names() == ["anthropic"]
            assert c.providers.get("anthropic").kind == "anthropic"
            public = c.providers.config("anthropic").to_public_dict()
            assert FAKE_ANTHROPIC_KEY not in str(public)
        finally:
            c.close()

    def test_context_truncation_strategy_wired_from_settings(self, tmp_path: Path) -> None:
        settings = Settings(
            db_path=str(tmp_path / "c.db"),
            api_token="t",
            operator_key="o",
            log_level="ERROR",
            context_truncation="error",
            model_provider="mock",
            model="mock-fast",
        )
        c = build_container(settings, env={})
        try:
            assert c.model_context_builder is not None
            assert c.model_context_builder.budget.strategy is TruncationStrategy.ERROR
        finally:
            c.close()

    def test_redactor_uses_configured_tokens_not_env_only(self, tmp_path: Path) -> None:
        settings = Settings(
            db_path=str(tmp_path / "c.db"),
            api_token="my-secret-api-token-value",
            operator_key="my-secret-operator-key-value",
            log_level="ERROR",
        )
        c = build_container(
            settings,
            env={"AGENT_CORE_ANTHROPIC_API_KEY": FAKE_ANTHROPIC_KEY},
        )
        try:
            assert c.model_context_builder is not None
            redacted = c.model_context_builder.redactor.redact_text(
                f"tokens: my-secret-api-token-value my-secret-operator-key-value "
                f"{FAKE_ANTHROPIC_KEY}"
            )
            assert "my-secret-api-token-value" not in redacted
            assert "my-secret-operator-key-value" not in redacted
            assert FAKE_ANTHROPIC_KEY not in redacted
        finally:
            c.close()


class TestGeminiProviderConfigFromEnv:
    def test_gemini_configured_when_gemini_api_key_present(self) -> None:
        configs = provider_configs_from_env(
            {
                "GEMINI_API_KEY": FAKE_GEMINI_KEY,
                "AGENT_CORE_GEMINI_MODELS": "gemini-4-hydrogen,gemini-3.5-flash-lite",
                "AGENT_CORE_MODEL_PROVIDER": "gemini",
                "AGENT_CORE_MODEL": "gemini-4-hydrogen",
            }
        )
        assert [c.name for c in configs] == ["gemini"]
        gemini = configs[0]
        assert gemini.kind == "gemini"
        assert gemini.api_key == FAKE_GEMINI_KEY
        assert gemini.base_url == "https://generativelanguage.googleapis.com"
        assert gemini.default_model == "gemini-4-hydrogen"
        assert gemini.extra["models"] == ["gemini-4-hydrogen", "gemini-3.5-flash-lite"]
        public = gemini.to_public_dict()
        assert FAKE_GEMINI_KEY not in str(public)
        assert public["api_key_configured"] is True

    def test_agent_core_prefixed_gemini_key_is_also_accepted(self) -> None:
        configs = provider_configs_from_env({"AGENT_CORE_GEMINI_API_KEY": FAKE_GEMINI_AUTH_KEY})
        assert [c.name for c in configs] == ["gemini"]
        assert configs[0].kind == "gemini"

    def test_gemini_api_key_takes_precedence_over_prefixed_alias(self) -> None:
        configs = provider_configs_from_env(
            {
                "GEMINI_API_KEY": FAKE_GEMINI_KEY,
                "AGENT_CORE_GEMINI_API_KEY": FAKE_GEMINI_AUTH_KEY,
            }
        )
        assert configs[0].api_key == FAKE_GEMINI_KEY

    def test_gemini_api_keys_env_configures_multi_key_provider(self) -> None:
        configs = provider_configs_from_env(
            {"GEMINI_API_KEYS": f"{FAKE_GEMINI_KEY},{FAKE_GEMINI_AUTH_KEY}"}
        )
        assert [c.name for c in configs] == ["gemini"]
        assert configs[0].api_key == FAKE_GEMINI_KEY
        assert configs[0].api_keys == (FAKE_GEMINI_KEY, FAKE_GEMINI_AUTH_KEY)
        assert configs[0].effective_api_keys == (FAKE_GEMINI_KEY, FAKE_GEMINI_AUTH_KEY)
        public = configs[0].to_public_dict()
        assert public["api_key_configured"] is True
        assert public["api_key_count"] == 2
        assert FAKE_GEMINI_KEY not in str(public)
        assert FAKE_GEMINI_AUTH_KEY not in str(public)

    def test_gemini_disabled_flag(self) -> None:
        configs = provider_configs_from_env(
            {"GEMINI_API_KEY": FAKE_GEMINI_KEY, "AGENT_CORE_GEMINI_ENABLED": "false"}
        )
        assert configs[0].enabled is False

    def test_gemini_custom_base_url(self) -> None:
        configs = provider_configs_from_env(
            {
                "GEMINI_API_KEY": FAKE_GEMINI_KEY,
                "AGENT_CORE_GEMINI_BASE_URL": "https://proxy.internal.example",
            }
        )
        assert configs[0].base_url == "https://proxy.internal.example"

    def test_gemini_thinking_level_env_is_validated(self) -> None:
        configs = provider_configs_from_env(
            {"GEMINI_API_KEY": FAKE_GEMINI_KEY, "AGENT_CORE_GEMINI_THINKING_LEVEL": "LOW"}
        )
        assert configs[0].extra["thinking_level"] == "low"
        with pytest.raises(ConfigError):
            provider_configs_from_env(
                {"GEMINI_API_KEY": FAKE_GEMINI_KEY, "AGENT_CORE_GEMINI_THINKING_LEVEL": "extreme"}
            )

    def test_invalid_gemini_base_url_raises_config_error(self) -> None:
        with pytest.raises(ConfigError):
            provider_configs_from_env(
                {"GEMINI_API_KEY": FAKE_GEMINI_KEY, "AGENT_CORE_GEMINI_BASE_URL": "not-a-url"}
            )

    def test_mock_and_gemini_can_coexist(self) -> None:
        configs = provider_configs_from_env(
            {"GEMINI_API_KEY": FAKE_GEMINI_KEY, "AGENT_CORE_MOCK_PROVIDERS": "mock, mock2"}
        )
        assert [c.name for c in configs] == ["gemini", "mock", "mock2"]

    def test_no_gemini_provider_without_key_and_mock_default_applies(self) -> None:
        configs = provider_configs_from_env({})
        assert [c.name for c in configs] == ["mock"]
        assert configs[0].kind == "mock"

    def test_build_provider_from_config_gemini(self) -> None:
        from agent_core.providers.gemini import DEFAULT_GEMINI_MODELS, GeminiProvider

        provider = build_provider_from_config(
            ProviderConfig(
                name="gemini",
                kind="gemini",
                api_key=FAKE_GEMINI_KEY,
                base_url="https://generativelanguage.googleapis.com",
                extra={
                    "models": ["gemini-4-hydrogen", "custom-gemini-model"],
                    "thinking_level": "low",
                },
            )
        )
        assert isinstance(provider, GeminiProvider)
        model_names = [m.name for m in provider.models()]
        assert model_names == ["gemini-4-hydrogen", "custom-gemini-model"]
        # The known model keeps its documented capabilities; the configured
        # unknown name gets conservative defaults instead of being dropped.
        known = provider.capabilities("gemini-4-hydrogen")
        custom = provider.capabilities("custom-gemini-model")
        assert known is not None and custom is not None
        assert known.max_context_tokens == DEFAULT_GEMINI_MODELS[0].capabilities.max_context_tokens
        assert custom.max_context_tokens == 1_048_576

    def test_gemini_env_builds_provider_in_container(self, tmp_path: Path) -> None:
        from agent_core.providers.gemini import GeminiProvider

        settings = Settings(
            db_path=str(tmp_path / "c.db"),
            api_token="t",
            operator_key="o",
            log_level="ERROR",
            model_provider="gemini",
            model="gemini-4-hydrogen",
        )
        secret = FAKE_GEMINI_KEY
        c = build_container(settings, env={"GEMINI_API_KEY": secret})
        try:
            assert c.providers is not None
            assert c.providers.names() == ["gemini"]
            provider = c.providers.get("gemini")
            assert isinstance(provider, GeminiProvider)
            assert provider.kind == "gemini"
            public = c.providers.config("gemini").to_public_dict()
            assert secret not in str(public)
            assert public["api_key_configured"] is True
            # The key is also registered as an explicit redaction secret.
            assert c.model_context_builder is not None
            redacted = c.model_context_builder.redactor.redact_text(f"leak: {secret}")
            assert secret not in redacted
        finally:
            c.close()

    def test_gemini_provider_health_requires_credentials(self, tmp_path: Path) -> None:
        from agent_core.providers.gemini import GeminiProvider
        from agent_core.providers.registry import ProviderRegistry

        registry = ProviderRegistry()
        registry.register(
            GeminiProvider(api_key=None),
            ProviderConfig(
                name="gemini",
                kind="gemini",
                base_url="https://generativelanguage.googleapis.com",
            ),
        )
        health = registry.health("gemini")
        assert health.status == "credentials_missing"
        assert health.available is False


class TestPhase3Settings:
    """Task retry / worker / memory / session-expiry settings."""

    def test_defaults(self) -> None:
        settings = Settings()
        assert settings.task_retry_base_delay_seconds == 1.0
        assert settings.task_retry_max_delay_seconds == 300.0
        assert settings.worker_enabled is False
        assert settings.worker_poll_interval_seconds == 1.0
        assert settings.worker_batch_size == 10
        assert settings.memory_max_records_per_agent == 500
        assert settings.memory_max_tokens == 1024
        assert settings.memory_retrieval_limit == 8
        assert settings.session_ttl_seconds == 0

    def test_from_env_reads_phase3_settings(self, tmp_path: Path) -> None:
        env = {
            "AGENT_CORE_DB_PATH": str(tmp_path / "x.db"),
            "AGENT_CORE_API_TOKEN": "t",
            "AGENT_CORE_TASK_RETRY_BASE_DELAY_SECONDS": "2.5",
            "AGENT_CORE_TASK_RETRY_MAX_DELAY_SECONDS": "120",
            "AGENT_CORE_WORKER_ENABLED": "true",
            "AGENT_CORE_WORKER_POLL_INTERVAL_SECONDS": "0.25",
            "AGENT_CORE_WORKER_BATCH_SIZE": "25",
            "AGENT_CORE_MEMORY_MAX_RECORDS_PER_AGENT": "50",
            "AGENT_CORE_MEMORY_MAX_TOKENS": "0",
            "AGENT_CORE_MEMORY_RETRIEVAL_LIMIT": "3",
            "AGENT_CORE_SESSION_TTL_SECONDS": "3600",
        }
        settings = Settings.from_env(env)
        assert settings.task_retry_base_delay_seconds == 2.5
        assert settings.task_retry_max_delay_seconds == 120.0
        assert settings.worker_enabled is True
        assert settings.worker_poll_interval_seconds == 0.25
        assert settings.worker_batch_size == 25
        assert settings.memory_max_records_per_agent == 50
        assert settings.memory_max_tokens == 0
        assert settings.memory_retrieval_limit == 3
        assert settings.session_ttl_seconds == 3600

    @pytest.mark.parametrize(
        "env_overrides",
        [
            {"AGENT_CORE_TASK_RETRY_BASE_DELAY_SECONDS": "-1"},
            {"AGENT_CORE_TASK_RETRY_BASE_DELAY_SECONDS": "3601"},
            {"AGENT_CORE_TASK_RETRY_BASE_DELAY_SECONDS": "not-a-number"},
            {"AGENT_CORE_TASK_RETRY_MAX_DELAY_SECONDS": "0.5"},  # below the base delay
            {"AGENT_CORE_TASK_RETRY_MAX_DELAY_SECONDS": "86401"},
            {"AGENT_CORE_WORKER_ENABLED": "maybe"},
            {"AGENT_CORE_WORKER_POLL_INTERVAL_SECONDS": "0"},
            {"AGENT_CORE_WORKER_POLL_INTERVAL_SECONDS": "61"},
            {"AGENT_CORE_WORKER_BATCH_SIZE": "0"},
            {"AGENT_CORE_WORKER_BATCH_SIZE": "101"},
            {"AGENT_CORE_WORKER_BATCH_SIZE": "ten"},
            {"AGENT_CORE_MEMORY_MAX_RECORDS_PER_AGENT": "0"},
            {"AGENT_CORE_MEMORY_MAX_RECORDS_PER_AGENT": "100001"},
            {"AGENT_CORE_MEMORY_MAX_TOKENS": "-1"},
            {"AGENT_CORE_MEMORY_MAX_TOKENS": "32001"},
            {"AGENT_CORE_MEMORY_RETRIEVAL_LIMIT": "0"},
            {"AGENT_CORE_MEMORY_RETRIEVAL_LIMIT": "51"},
            {"AGENT_CORE_SESSION_TTL_SECONDS": "-1"},
            {"AGENT_CORE_SESSION_TTL_SECONDS": "31536001"},  # 365 days + 1s
        ],
    )
    def test_invalid_phase3_configuration_raises_config_error(
        self, tmp_path: Path, env_overrides: dict[str, str]
    ) -> None:
        env = {"AGENT_CORE_DB_PATH": str(tmp_path / "db.sqlite"), "AGENT_CORE_API_TOKEN": "t"}
        env.update(env_overrides)
        with pytest.raises(ConfigError):
            Settings.from_env(env)

    def test_public_dict_reports_phase3_sections(self) -> None:
        public = Settings().to_public_dict()
        assert public["tasks"] == {
            "retry_base_delay_seconds": 1.0,
            "retry_max_delay_seconds": 300.0,
        }
        assert public["worker"] == {
            "enabled": False,
            "poll_interval_seconds": 1.0,
            "batch_size": 10,
            "concurrency": 1,
        }
        assert public["env"] == "development"
        assert public["api"] == {"rate_limit_per_minute": 0, "request_id_header": "X-Request-Id"}
        assert public["diagnostics"] == {"stuck_task_seconds": 900}
        assert public["coordination"] == {"agent_max_concurrent_tasks": 1}
        assert public["memory"] == {
            "max_records_per_agent": 500,
            "max_tokens": 1024,
            "retrieval_limit": 8,
        }
        assert public["sessions"] == {"ttl_seconds": 0}

    def test_container_wires_phase3_settings(self, tmp_path: Path) -> None:
        from agent_core.agents.service import RegisterAgentRequest
        from agent_core.memory.permissions import MemoryActor

        settings = Settings(
            db_path=str(tmp_path / "wired.db"),
            api_token="t",
            log_level="ERROR",
            task_retry_base_delay_seconds=2.0,
            task_retry_max_delay_seconds=20.0,
            worker_poll_interval_seconds=0.5,
            worker_batch_size=3,
            memory_max_records_per_agent=2,
            memory_max_tokens=256,
            memory_retrieval_limit=4,
            session_ttl_seconds=600,
        )
        container = build_container(settings, env={})
        try:
            assert container.worker is not None
            status = container.worker.status()
            assert status["poll_interval_seconds"] == 0.5
            assert status["batch_size"] == 3
            assert container.tasks.retry_delay_seconds(3) == 8.0
            assert container.tasks.retry_delay_seconds(5) == 20.0  # capped

            agent = container.agents.register(RegisterAgentRequest(name="wired"))
            actor = MemoryActor.agent(agent.id)
            for index in range(3):
                container.memories.remember(
                    agent_id=agent.id, content=f"record {index}", actor=actor
                )
            assert container.memories.count(agent.id) == 2

            assert container.model_runner is not None
            assert container.model_runner._memory_max_tokens == 256
            assert container.model_runner._memory_limit == 4

            session = container.sessions.create(agent_id=agent.id)
            assert session.expires_at is not None
            assert (session.expires_at - session.created_at).total_seconds() == 600
        finally:
            container.close()


class TestExtensionSettings:
    """Tool extension allowlist and capability grants."""

    def test_defaults_deny_every_extension(self) -> None:
        settings = Settings()
        assert settings.extension_allowlist == ()
        assert settings.extension_capabilities == ()

    def test_from_env_parses_comma_separated_lists(self, tmp_path: Path) -> None:
        env = {
            "AGENT_CORE_DB_PATH": str(tmp_path / "db.sqlite"),
            "AGENT_CORE_API_TOKEN": "t",
            "AGENT_CORE_EXTENSION_ALLOWLIST": " demo , other.ext ,, ",
            "AGENT_CORE_EXTENSION_CAPABILITIES": "network, filesystem ,",
        }
        settings = Settings.from_env(env)
        assert settings.extension_allowlist == ("demo", "other.ext")
        assert settings.extension_capabilities == ("network", "filesystem")

    def test_empty_values_mean_no_extensions(self, tmp_path: Path) -> None:
        env = {
            "AGENT_CORE_DB_PATH": str(tmp_path / "db.sqlite"),
            "AGENT_CORE_EXTENSION_ALLOWLIST": "",
            "AGENT_CORE_EXTENSION_CAPABILITIES": " , ",
        }
        settings = Settings.from_env(env)
        assert settings.extension_allowlist == ()
        assert settings.extension_capabilities == ()

    @pytest.mark.parametrize(
        "env_overrides",
        [
            {"AGENT_CORE_EXTENSION_ALLOWLIST": "Demo"},
            {"AGENT_CORE_EXTENSION_ALLOWLIST": "demo/../etc"},
            {"AGENT_CORE_EXTENSION_ALLOWLIST": "demo, bad name"},
            {"AGENT_CORE_EXTENSION_CAPABILITIES": "sudo"},
            {"AGENT_CORE_EXTENSION_CAPABILITIES": "network,shell"},
        ],
    )
    def test_invalid_extension_configuration_raises_config_error(
        self, tmp_path: Path, env_overrides: dict[str, str]
    ) -> None:
        env = {"AGENT_CORE_DB_PATH": str(tmp_path / "db.sqlite"), "AGENT_CORE_API_TOKEN": "t"}
        env.update(env_overrides)
        with pytest.raises(ConfigError):
            Settings.from_env(env)

    def test_direct_construction_is_validated(self) -> None:
        with pytest.raises(ConfigError):
            Settings(extension_allowlist=("Bad Name",)).validate()
        with pytest.raises(ConfigError):
            Settings(extension_capabilities=("telepathy",)).validate()
        Settings(extension_allowlist=("demo",), extension_capabilities=("network",)).validate()

    def test_public_dict_reports_the_extension_policy(self) -> None:
        public = Settings(
            extension_allowlist=("demo",), extension_capabilities=("network",)
        ).to_public_dict()
        assert public["extensions"] == {
            "allowlist": ["demo"],
            "capabilities": ["network"],
        }
        assert Settings().to_public_dict()["extensions"] == {"allowlist": [], "capabilities": []}

    def test_container_wires_the_host_from_settings(self, tmp_path: Path) -> None:
        settings = Settings(
            db_path=str(tmp_path / "db.sqlite"),
            api_token="t",
            extension_allowlist=("demo",),
            extension_capabilities=("network",),
        )
        container = build_container(settings, env={})
        try:
            assert container.extensions.allowlist == frozenset({"demo"})
            assert container.extensions.active() == []
        finally:
            container.close()


class TestBudgetConfiguration:
    def test_budget_defaults(self) -> None:
        settings = Settings.from_env({})
        assert settings.budget_max_tokens == 100_000
        assert settings.budget_max_cost_usd == 10.0
        assert settings.budget_fail_on_unknown_pricing is False

    def test_budget_is_read_from_the_environment(self) -> None:
        settings = Settings.from_env(
            {
                "AGENT_CORE_BUDGET_MAX_TOKENS": "250000",
                "AGENT_CORE_BUDGET_MAX_COST_USD": "1.25",
                "AGENT_CORE_BUDGET_FAIL_ON_UNKNOWN_PRICING": "true",
            }
        )
        assert settings.budget_max_tokens == 250_000
        assert settings.budget_max_cost_usd == 1.25
        assert settings.budget_fail_on_unknown_pricing is True

    @pytest.mark.parametrize(
        ("env", "message"),
        [
            ({"AGENT_CORE_BUDGET_MAX_TOKENS": "-1"}, "AGENT_CORE_BUDGET_MAX_TOKENS"),
            ({"AGENT_CORE_BUDGET_MAX_TOKENS": "lots"}, "AGENT_CORE_BUDGET_MAX_TOKENS"),
            ({"AGENT_CORE_BUDGET_MAX_COST_USD": "-0.5"}, "AGENT_CORE_BUDGET_MAX_COST_USD"),
            ({"AGENT_CORE_BUDGET_MAX_COST_USD": "nan"}, "AGENT_CORE_BUDGET_MAX_COST_USD"),
            ({"AGENT_CORE_BUDGET_MAX_COST_USD": "inf"}, "AGENT_CORE_BUDGET_MAX_COST_USD"),
            (
                {"AGENT_CORE_BUDGET_FAIL_ON_UNKNOWN_PRICING": "maybe"},
                "AGENT_CORE_BUDGET_FAIL_ON_UNKNOWN_PRICING",
            ),
        ],
    )
    def test_invalid_budget_values_fail_closed(self, env: dict[str, str], message: str) -> None:
        with pytest.raises(ConfigError, match=message):
            Settings.from_env(env)

    def test_budget_is_in_the_public_config(self) -> None:
        public = Settings.from_env({}).to_public_dict()
        assert public["budget"] == {
            "max_tokens": 100_000,
            "max_cost_usd": 10.0,
            "fail_on_unknown_pricing": False,
        }

    def test_zero_budget_is_valid(self) -> None:
        Settings(budget_max_tokens=0, budget_max_cost_usd=0.0).validate()
