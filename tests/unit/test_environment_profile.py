"""Environment profiles and provider credential format validation.

``AGENT_CORE_ENV`` selects how strict startup is.  ``production`` refuses to
start without an API token and an operator key, refuses ``DEBUG`` logging and
never registers the implicit mock provider.  Provider keys are format-checked
at startup so a typo fails loudly instead of at the first model call.
"""

from __future__ import annotations

from pathlib import Path

import pytest

from agent_core.bootstrap import (
    build_container,
    build_provider_from_config,
    default_provider_registry,
)
from agent_core.config import ENVIRONMENTS, Settings
from agent_core.errors import ConfigError
from agent_core.providers.config import ProviderConfig, provider_configs_from_env

ANTHROPIC_KEY = "sk-ant-test-only-not-a-real-key-000000"
GEMINI_KEY = "AIzaSyTestOnlyNotARealKey0000000000000000"
GEMINI_AUTH_KEY = "AQ.TestOnlyNotARealAuthKey000000"


def _production_env(**overrides: str) -> dict[str, str]:
    env = {
        "AGENT_CORE_ENV": "production",
        "AGENT_CORE_API_TOKEN": "prod-api-token-value",
        "AGENT_CORE_OPERATOR_KEY": "prod-operator-key-value",
    }
    env.update(overrides)
    return env


class TestEnvironmentProfile:
    def test_default_is_development(self) -> None:
        settings = Settings.from_env({})
        assert settings.env == "development"
        assert settings.is_production is False

    @pytest.mark.parametrize("value", ["test", "TEST", " production ", "Production"])
    def test_value_is_normalised(self, value: str) -> None:
        settings = Settings.from_env(_production_env(AGENT_CORE_ENV=value))
        assert settings.env == value.strip().lower()

    def test_unknown_profile_is_rejected(self) -> None:
        with pytest.raises(ConfigError) as excinfo:
            Settings.from_env({"AGENT_CORE_ENV": "staging"})
        assert excinfo.value.details == {
            "field": "AGENT_CORE_ENV",
            "allowed": sorted(ENVIRONMENTS),
        }

    def test_production_requires_a_token_an_operator_key_and_no_debug_logging(self) -> None:
        settings = Settings.from_env(_production_env())
        assert settings.is_production is True
        assert settings.validate_profile() is None

    @pytest.mark.parametrize(
        ("overrides", "missing"),
        [
            ({"AGENT_CORE_API_TOKEN": ""}, "AGENT_CORE_API_TOKEN"),
            ({"AGENT_CORE_OPERATOR_KEY": ""}, "AGENT_CORE_OPERATOR_KEY"),
            ({"AGENT_CORE_LOG_LEVEL": "debug"}, "AGENT_CORE_LOG_LEVEL"),
        ],
    )
    def test_production_rejects_insecure_settings(
        self, overrides: dict[str, str], missing: str
    ) -> None:
        with pytest.raises(ConfigError) as excinfo:
            Settings.from_env(_production_env(**overrides))
        assert missing in excinfo.value.message
        assert "prod-api-token-value" not in str(excinfo.value)
        assert "prod-operator-key-value" not in str(excinfo.value)

    def test_development_and_test_do_not_require_anything(self) -> None:
        assert Settings.from_env({"AGENT_CORE_ENV": "development"}).validate_profile() is None
        assert Settings.from_env({"AGENT_CORE_ENV": "test"}).validate_profile() is None

    def test_validate_calls_the_profile_rules(self) -> None:
        with pytest.raises(ConfigError):
            Settings(env="production").validate()

    def test_container_refuses_to_build_an_insecure_production(self, tmp_path: Path) -> None:
        settings = Settings(
            db_path=str(tmp_path / "prod.db"),
            env="production",
            api_token=None,
            operator_key="k",
            log_level="INFO",
        )
        with pytest.raises(ConfigError):
            build_container(settings, env={})

    def test_public_dict_reports_the_profile_without_secrets(self) -> None:
        public = Settings.from_env(_production_env()).to_public_dict()
        assert public["env"] == "production"
        assert public["api_token_configured"] is True
        assert public["operator_key_configured"] is True
        rendered = str(public)
        assert "prod-api-token-value" not in rendered
        assert "prod-operator-key-value" not in rendered

    def test_public_dict_can_omit_the_database_path(self) -> None:
        settings = Settings(db_path="/srv/secret/agent.db")
        assert settings.to_public_dict()["db_path"] == "/srv/secret/agent.db"
        assert "db_path" not in settings.to_public_dict(include_paths=False)


class TestIncrementSettings:
    def test_read_from_env(self) -> None:
        settings = Settings.from_env(
            {
                "AGENT_CORE_API_RATE_LIMIT_PER_MINUTE": "120",
                "AGENT_CORE_DIAGNOSTICS_STUCK_TASK_SECONDS": "60",
                "AGENT_CORE_AGENT_MAX_CONCURRENT_TASKS": "4",
                "AGENT_CORE_WORKER_CONCURRENCY": "8",
            }
        )
        assert settings.api_rate_limit_per_minute == 120
        assert settings.diagnostics_stuck_task_seconds == 60
        assert settings.agent_max_concurrent_tasks == 4
        assert settings.worker_concurrency == 8

    @pytest.mark.parametrize(
        "overrides",
        [
            {"AGENT_CORE_API_RATE_LIMIT_PER_MINUTE": "-1"},
            {"AGENT_CORE_API_RATE_LIMIT_PER_MINUTE": "1000001"},
            {"AGENT_CORE_API_RATE_LIMIT_PER_MINUTE": "lots"},
            {"AGENT_CORE_DIAGNOSTICS_STUCK_TASK_SECONDS": "59"},
            {"AGENT_CORE_DIAGNOSTICS_STUCK_TASK_SECONDS": "86401"},
            {"AGENT_CORE_AGENT_MAX_CONCURRENT_TASKS": "0"},
            {"AGENT_CORE_AGENT_MAX_CONCURRENT_TASKS": "101"},
            {"AGENT_CORE_WORKER_CONCURRENCY": "0"},
            {"AGENT_CORE_WORKER_CONCURRENCY": "33"},
        ],
    )
    def test_out_of_range_values_are_rejected(self, overrides: dict[str, str]) -> None:
        with pytest.raises(ConfigError):
            Settings.from_env(overrides)

    def test_container_wires_the_limiter_and_the_concurrency_limit(self, tmp_path: Path) -> None:
        settings = Settings(
            db_path=str(tmp_path / "wired.db"),
            api_token="t",
            log_level="ERROR",
            api_rate_limit_per_minute=30,
            agent_max_concurrent_tasks=3,
            worker_concurrency=2,
        )
        container = build_container(settings, env={})
        try:
            assert container.rate_limiter is not None
            assert container.rate_limiter.limit == 30
            assert container.tasks.agent_max_concurrent_tasks == 3
            assert container.queue is not None
            assert container.queue.agent_max_concurrent_tasks == 3
            assert container.worker is not None
            assert container.worker.concurrency == 2
        finally:
            container.close()

    def test_the_limiter_is_absent_when_disabled(self, tmp_path: Path) -> None:
        container = build_container(
            Settings(db_path=str(tmp_path / "off.db"), log_level="ERROR"), env={}
        )
        try:
            assert container.rate_limiter is None
        finally:
            container.close()


class TestImplicitMockProvider:
    def test_development_registers_the_implicit_mock(self) -> None:
        registry = default_provider_registry(Settings(), env={})
        assert registry.names() == ["mock"]

    def test_production_does_not_register_an_implicit_mock(self) -> None:
        settings = Settings.from_env(_production_env())
        assert default_provider_registry(settings, env={}).names() == []

    def test_production_still_honours_an_explicit_mock(self) -> None:
        settings = Settings.from_env(_production_env())
        registry = default_provider_registry(settings, env={"AGENT_CORE_MOCK_PROVIDERS": "mock"})
        assert registry.names() == ["mock"]

    def test_production_registers_a_real_provider(self) -> None:
        settings = Settings.from_env(_production_env())
        registry = default_provider_registry(settings, env={"GEMINI_API_KEY": GEMINI_KEY})
        assert registry.names() == ["gemini"]

    def test_a_real_provider_replaces_the_implicit_mock_in_development(self) -> None:
        registry = default_provider_registry(Settings(), env={"GEMINI_API_KEY": GEMINI_KEY})
        assert registry.names() == ["gemini"]

    def test_include_mock_default_flag(self) -> None:
        assert provider_configs_from_env({}) == provider_configs_from_env(
            {}, include_mock_default=True
        )
        assert [c.name for c in provider_configs_from_env({}, include_mock_default=False)] == []


class TestProviderKeyFormat:
    @pytest.mark.parametrize("key", [ANTHROPIC_KEY, "sk-ant-" + "a" * 16, "sk-ant-x_y-z" * 3])
    def test_well_formed_anthropic_keys_are_accepted(self, key: str) -> None:
        configs = provider_configs_from_env({"AGENT_CORE_ANTHROPIC_API_KEY": key})
        assert configs[0].api_key == key
        assert configs[0].to_public_dict()["key_validation_skipped"] is False

    @pytest.mark.parametrize("key", [GEMINI_KEY, GEMINI_AUTH_KEY, "AIza" + "0" * 30])
    def test_well_formed_gemini_keys_are_accepted(self, key: str) -> None:
        configs = provider_configs_from_env({"GEMINI_API_KEY": key})
        assert configs[0].api_key == key

    @pytest.mark.parametrize(
        "key",
        [
            "sk-ant-short",
            "sk-ant-abcdefghijklmno",  # 15 characters after the prefix
            "sk-ant-api03-abcdefghijklmnop!",  # illegal character
            "not-an-anthropic-key-at-all",
            "sk-proj-abcdefghijklmnopqrstuvwx",
        ],
    )
    def test_a_malformed_anthropic_key_fails_at_startup(self, key: str) -> None:
        with pytest.raises(ConfigError) as excinfo:
            provider_configs_from_env({"AGENT_CORE_ANTHROPIC_API_KEY": key})
        message = str(excinfo.value)
        assert key not in message
        assert "AGENT_CORE_ANTHROPIC_SKIP_KEY_VALIDATION" in message
        assert excinfo.value.details["skip_validation"] == (
            "AGENT_CORE_ANTHROPIC_SKIP_KEY_VALIDATION"
        )

    @pytest.mark.parametrize(
        "key",
        [
            "not-a-real-gemini-key-000000",
            "AIzaShort",
            "AIza" + "0" * 29,  # one character too short
            "AQ.short",
            "AQ." + "0" * 19,
        ],
    )
    def test_a_malformed_gemini_key_fails_at_startup(self, key: str) -> None:
        with pytest.raises(ConfigError) as excinfo:
            provider_configs_from_env({"GEMINI_API_KEY": key})
        assert key not in str(excinfo.value)
        assert excinfo.value.details["field"] == "AGENT_CORE_GEMINI_API_KEY"

    def test_skip_flag_accepts_an_opaque_key(self) -> None:
        configs = provider_configs_from_env(
            {
                "AGENT_CORE_ANTHROPIC_API_KEY": "proxy-issued-credential",
                "AGENT_CORE_ANTHROPIC_SKIP_KEY_VALIDATION": "true",
                "GEMINI_API_KEY": "proxy-issued-gemini-credential",
                "AGENT_CORE_GEMINI_SKIP_KEY_VALIDATION": "yes",
            }
        )
        assert [c.kind for c in configs] == ["anthropic", "gemini"]
        assert all(c.to_public_dict()["key_validation_skipped"] for c in configs)

    def test_skip_flag_must_be_a_boolean(self) -> None:
        with pytest.raises(ConfigError):
            provider_configs_from_env(
                {
                    "GEMINI_API_KEY": GEMINI_KEY,
                    "AGENT_CORE_GEMINI_SKIP_KEY_VALIDATION": "maybe",
                }
            )

    def test_a_missing_key_is_still_allowed(self) -> None:
        configs = provider_configs_from_env(
            {"AGENT_CORE_ANTHROPIC_ENABLED": "true"}  # no key at all
        )
        assert configs[0].kind == "mock"  # no key -> no anthropic provider -> implicit mock
        explicit = ProviderConfig(
            name="anthropic", kind="anthropic", base_url="https://api.anthropic.com"
        )
        explicit.validate()
        assert explicit.has_credentials is False

    def test_validation_also_runs_when_a_provider_is_built_directly(self) -> None:
        with pytest.raises(ConfigError):
            build_provider_from_config(
                ProviderConfig(
                    name="anthropic",
                    kind="anthropic",
                    api_key="nope",
                    base_url="https://api.anthropic.com",
                )
            )

    def test_mock_providers_ignore_the_key_check(self) -> None:
        provider = build_provider_from_config(ProviderConfig(name="m", kind="mock", api_key="k"))
        assert provider.kind == "mock"

    def test_a_well_formed_key_can_still_be_wrong(self) -> None:
        # The check is about format only; the provider is built and reports
        # itself as configured.
        provider = build_provider_from_config(
            ProviderConfig(
                name="gemini",
                kind="gemini",
                api_key=GEMINI_KEY,
                base_url="https://generativelanguage.googleapis.com",
            )
        )
        assert provider.kind == "gemini"
