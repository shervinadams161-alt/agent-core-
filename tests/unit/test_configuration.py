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
                "AGENT_CORE_ANTHROPIC_API_KEY": "sk-ant-not-real-key",
                "AGENT_CORE_ANTHROPIC_MODELS": "claude-sonnet-5-5,claude-haiku-4-5",
                "AGENT_CORE_MODEL_PROVIDER": "anthropic",
                "AGENT_CORE_MODEL": "claude-sonnet-5-5",
            }
        )
        assert [c.name for c in configs] == ["anthropic"]
        anthropic = configs[0]
        assert anthropic.kind == "anthropic"
        assert anthropic.api_key == "sk-ant-not-real-key"
        assert anthropic.base_url == "https://api.anthropic.com"
        assert anthropic.default_model == "claude-sonnet-5-5"
        assert anthropic.extra["models"] == ["claude-sonnet-5-5", "claude-haiku-4-5"]
        public = anthropic.to_public_dict()
        assert "sk-ant-not-real-key" not in str(public)
        assert public["api_key_configured"] is True

    def test_anthropic_disabled_flag(self) -> None:
        configs = provider_configs_from_env(
            {"AGENT_CORE_ANTHROPIC_API_KEY": "sk-ant-x", "AGENT_CORE_ANTHROPIC_ENABLED": "false"}
        )
        assert configs[0].enabled is False

    def test_mock_and_anthropic_can_coexist(self) -> None:
        configs = provider_configs_from_env(
            {
                "AGENT_CORE_ANTHROPIC_API_KEY": "sk-ant-x",
                "AGENT_CORE_MOCK_PROVIDERS": "mock, mock2",
            }
        )
        assert [c.name for c in configs] == ["anthropic", "mock", "mock2"]

    def test_custom_anthropic_base_url(self) -> None:
        configs = provider_configs_from_env(
            {
                "AGENT_CORE_ANTHROPIC_API_KEY": "k",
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
                {"AGENT_CORE_ANTHROPIC_API_KEY": "k", "AGENT_CORE_ANTHROPIC_BASE_URL": "not-a-url"}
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
                api_key="k",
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
            env={"AGENT_CORE_ANTHROPIC_API_KEY": "sk-ant-test-key-not-real"},
        )
        try:
            assert c.providers is not None
            assert c.providers.names() == ["anthropic"]
            assert c.providers.get("anthropic").kind == "anthropic"
            public = c.providers.config("anthropic").to_public_dict()
            assert "sk-ant-test-key-not-real" not in str(public)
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
            env={"AGENT_CORE_ANTHROPIC_API_KEY": "sk-ant-env-secret-value"},
        )
        try:
            assert c.model_context_builder is not None
            redacted = c.model_context_builder.redactor.redact_text(
                "tokens: my-secret-api-token-value my-secret-operator-key-value "
                "sk-ant-env-secret-value"
            )
            assert "my-secret-api-token-value" not in redacted
            assert "my-secret-operator-key-value" not in redacted
            assert "sk-ant-env-secret-value" not in redacted
        finally:
            c.close()


class TestGeminiProviderConfigFromEnv:
    def test_gemini_configured_when_gemini_api_key_present(self) -> None:
        configs = provider_configs_from_env(
            {
                "GEMINI_API_KEY": "not-a-real-gemini-key-000000",
                "AGENT_CORE_GEMINI_MODELS": "gemini-4-hydrogen,gemini-3.5-flash-lite",
                "AGENT_CORE_MODEL_PROVIDER": "gemini",
                "AGENT_CORE_MODEL": "gemini-4-hydrogen",
            }
        )
        assert [c.name for c in configs] == ["gemini"]
        gemini = configs[0]
        assert gemini.kind == "gemini"
        assert gemini.api_key == "not-a-real-gemini-key-000000"
        assert gemini.base_url == "https://generativelanguage.googleapis.com"
        assert gemini.default_model == "gemini-4-hydrogen"
        assert gemini.extra["models"] == ["gemini-4-hydrogen", "gemini-3.5-flash-lite"]
        public = gemini.to_public_dict()
        assert "not-a-real-gemini-key-000000" not in str(public)
        assert public["api_key_configured"] is True

    def test_agent_core_prefixed_gemini_key_is_also_accepted(self) -> None:
        configs = provider_configs_from_env(
            {"AGENT_CORE_GEMINI_API_KEY": "not-a-real-gemini-key-111111"}
        )
        assert [c.name for c in configs] == ["gemini"]
        assert configs[0].kind == "gemini"

    def test_gemini_api_key_takes_precedence_over_prefixed_alias(self) -> None:
        configs = provider_configs_from_env(
            {
                "GEMINI_API_KEY": "primary-key-value-000000",
                "AGENT_CORE_GEMINI_API_KEY": "alias-key-value-111111",
            }
        )
        assert configs[0].api_key == "primary-key-value-000000"

    def test_gemini_disabled_flag(self) -> None:
        configs = provider_configs_from_env(
            {"GEMINI_API_KEY": "x", "AGENT_CORE_GEMINI_ENABLED": "false"}
        )
        assert configs[0].enabled is False

    def test_gemini_custom_base_url(self) -> None:
        configs = provider_configs_from_env(
            {
                "GEMINI_API_KEY": "x",
                "AGENT_CORE_GEMINI_BASE_URL": "https://proxy.internal.example",
            }
        )
        assert configs[0].base_url == "https://proxy.internal.example"

    def test_gemini_thinking_level_env_is_validated(self) -> None:
        configs = provider_configs_from_env(
            {"GEMINI_API_KEY": "x", "AGENT_CORE_GEMINI_THINKING_LEVEL": "LOW"}
        )
        assert configs[0].extra["thinking_level"] == "low"
        with pytest.raises(ConfigError):
            provider_configs_from_env(
                {"GEMINI_API_KEY": "x", "AGENT_CORE_GEMINI_THINKING_LEVEL": "extreme"}
            )

    def test_invalid_gemini_base_url_raises_config_error(self) -> None:
        with pytest.raises(ConfigError):
            provider_configs_from_env(
                {"GEMINI_API_KEY": "x", "AGENT_CORE_GEMINI_BASE_URL": "not-a-url"}
            )

    def test_mock_and_gemini_can_coexist(self) -> None:
        configs = provider_configs_from_env(
            {"GEMINI_API_KEY": "x", "AGENT_CORE_MOCK_PROVIDERS": "mock, mock2"}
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
                api_key="k",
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
        secret = "not-a-real-gemini-key-222222"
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
