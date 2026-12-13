"""Tests for coach_web.config."""

from typing import cast

import pytest
from pydantic import SecretStr

from coach_web.agent import OpenRouterClient, create_agent
from coach_web.config import (
    MCPAuthConfigError,
    Settings,
    get_settings,
    validate_mcp_auth_config,
)


class TestSettings:
    """Settings loading and caching behaviour."""

    def test_default_values(self) -> None:
        """Default values are provided when env vars are absent."""
        get_settings.cache_clear()
        settings = get_settings()

        assert settings.COACH_MCP_URL == "http://coach-mcp:8000/sse"
        assert settings.CACHE_TTL_SECONDS == 60
        assert settings.LOG_LEVEL == "INFO"
        assert settings.APP_HOST == "0.0.0.0"  # noqa: S104
        assert settings.APP_PORT == 8000
        assert settings.CORS_ORIGINS == ["http://localhost:8000"]

    def test_service_name_is_constant(self) -> None:
        """The service name identifies coach-web in the health payload."""
        get_settings.cache_clear()

        assert get_settings().service_name == "coach-web"

    def test_retired_github_settings_are_absent_and_ignored(
        self, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        """#442: the five GITHUB_* fields are gone; legacy env is absorbed.

        ``extra="ignore"`` is the ratified transition mechanism (MADR-0033):
        leftover compose env lines from the 3-container topology must never
        boot-fail the app, but the settings no longer carry them either.
        """
        monkeypatch.setenv("GITHUB_TOKEN", "ghp_legacy")
        monkeypatch.setenv("GITHUB_REPO", "fpittelo/coach")
        monkeypatch.setenv("GITHUB_MCP_URL", "http://github-mcp:8001/")

        settings = Settings()

        assert not hasattr(settings, "GITHUB_TOKEN")
        assert not hasattr(settings, "GITHUB_REPO")
        assert not hasattr(settings, "GITHUB_MCP_URL")

    def test_agent_iteration_headroom_default_is_twenty(self) -> None:
        """AC1 (#472): the tool-iteration cap defaults to 20, not 8."""
        assert Settings().AGENT_MAX_TOOL_ITERATIONS == 20

    def test_debrief_nudge_freshness_defaults_to_72_hours(self) -> None:
        """AC2 (#476): the inline nudge freshness window defaults to 72h."""
        assert Settings().DEBRIEF_NUDGE_FRESHNESS_HOURS == 72

    def test_debrief_nudge_freshness_is_env_configurable(
        self, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        """AC2 (#476): the freshness window is lane-configurable."""
        monkeypatch.setenv("DEBRIEF_NUDGE_FRESHNESS_HOURS", "24")

        assert Settings().DEBRIEF_NUDGE_FRESHNESS_HOURS == 24

    def test_env_override(self, monkeypatch: pytest.MonkeyPatch) -> None:
        """Environment variables override defaults."""
        monkeypatch.setenv("COACH_MCP_URL", "http://override.local/mcp")
        monkeypatch.setenv("CACHE_TTL_SECONDS", "120")
        monkeypatch.setenv("LOG_LEVEL", "DEBUG")
        monkeypatch.setenv("APP_HOST", "127.0.0.1")
        monkeypatch.setenv("APP_PORT", "9000")
        monkeypatch.setenv("CORS_ORIGINS", '["https://coach.example.ch"]')
        get_settings.cache_clear()

        settings = get_settings()

        assert settings.COACH_MCP_URL == "http://override.local/mcp"
        assert settings.CACHE_TTL_SECONDS == 120
        assert settings.LOG_LEVEL == "DEBUG"
        assert settings.APP_HOST == "127.0.0.1"
        assert settings.APP_PORT == 9000
        assert settings.CORS_ORIGINS == ["https://coach.example.ch"]

    def test_get_settings_is_cached(self) -> None:
        """get_settings returns the same instance on repeated calls."""
        get_settings.cache_clear()
        first = get_settings()
        second = get_settings()

        assert first is second
        assert isinstance(first, Settings)


class TestEnvValueWhitespaceNormalization:
    """Secret Manager env payloads are trimmed at the config boundary (#393).

    Secret Manager values injected via ``secretKeyRef`` routinely carry a
    trailing newline; leaves that reach an outbound header make h11 reject the
    request (``Illegal header value b'Bearer sk-or-v1-…\\n'``).
    """

    @pytest.mark.parametrize("suffix", ["\n", "\r\n"])
    def test_openrouter_api_key_env_value_is_trimmed(
        self, monkeypatch: pytest.MonkeyPatch, suffix: str
    ) -> None:
        """A trailing line ending never survives into the settings value."""
        monkeypatch.setenv("OPENROUTER_API_KEY", f"sk-or-v1-test{suffix}")
        get_settings.cache_clear()

        assert get_settings().OPENROUTER_API_KEY == "sk-or-v1-test"

    async def test_trimmed_key_reaches_authorization_header(
        self, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        """Wiring: the normalized settings value reaches the ``Authorization`` header."""
        monkeypatch.setenv("OPENROUTER_API_KEY", "sk-or-v1-test\n")
        get_settings.cache_clear()

        agent = create_agent(get_settings())
        client = cast(OpenRouterClient, agent.client)
        try:
            assert client._headers()["Authorization"] == "Bearer sk-or-v1-test"
        finally:
            await client.close()


class TestDataEncryptionKey:
    """The C2 field-encryption key setting (MADR-0008 C5, #189)."""

    def test_env_value_with_trailing_newline_is_trimmed(
        self, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        """Regression pin: the Fernet key is trimmed too (SecretStr path, #393)."""
        monkeypatch.setenv("DATA_ENCRYPTION_KEY", "unit-test-fernet-key-value\n")
        get_settings.cache_clear()

        settings = get_settings()

        assert isinstance(settings.DATA_ENCRYPTION_KEY, SecretStr)
        assert settings.DATA_ENCRYPTION_KEY.get_secret_value() == "unit-test-fernet-key-value"

    def test_defaults_to_empty_secret(self, monkeypatch: pytest.MonkeyPatch) -> None:
        """Absent env var → empty SecretStr (fail-safe: saves answer 503).

        #243: the absence is pinned explicitly (the shared test environment
        injects a default key for the migration gate — this pin is about the
        Settings default when the variable is genuinely absent).
        """
        monkeypatch.delenv("DATA_ENCRYPTION_KEY", raising=False)
        get_settings.cache_clear()

        settings = get_settings()

        assert isinstance(settings.DATA_ENCRYPTION_KEY, SecretStr)
        assert settings.DATA_ENCRYPTION_KEY.get_secret_value() == ""

    def test_env_value_is_loaded_as_secret(self, monkeypatch: pytest.MonkeyPatch) -> None:
        """The env value is wrapped as SecretStr — never a plain str attribute."""
        monkeypatch.setenv("DATA_ENCRYPTION_KEY", "unit-test-fernet-key-value")
        get_settings.cache_clear()

        settings = get_settings()

        assert isinstance(settings.DATA_ENCRYPTION_KEY, SecretStr)
        assert settings.DATA_ENCRYPTION_KEY.get_secret_value() == "unit-test-fernet-key-value"

    def test_str_of_settings_does_not_expose_the_key(self, monkeypatch: pytest.MonkeyPatch) -> None:
        """Redaction pin (MADR-0008 C5): str()/repr() mask the secret value."""
        monkeypatch.setenv("DATA_ENCRYPTION_KEY", "unit-test-fernet-key-value")
        get_settings.cache_clear()

        settings = get_settings()

        assert "unit-test-fernet-key-value" not in str(settings)
        assert "unit-test-fernet-key-value" not in repr(settings)
        assert "**********" in repr(settings.DATA_ENCRYPTION_KEY)


class TestMCPAuthTokenSettings:
    """Shared coach-mcp bearer token (MADR-0034 F1, #467 AC1/C5)."""

    def test_defaults_to_empty_secret(self, monkeypatch: pytest.MonkeyPatch) -> None:
        """Absent env var → empty SecretStr (dev lane, unauthenticated mode)."""
        monkeypatch.delenv("COACH_MCP_AUTH_TOKEN", raising=False)
        monkeypatch.delenv("COACH_MCP_AUTH_REQUIRED", raising=False)
        get_settings.cache_clear()

        settings = get_settings()

        assert isinstance(settings.COACH_MCP_AUTH_TOKEN, SecretStr)
        assert settings.COACH_MCP_AUTH_TOKEN.get_secret_value() == ""
        assert settings.COACH_MCP_AUTH_REQUIRED is False

    def test_env_value_is_loaded_as_secret(self, monkeypatch: pytest.MonkeyPatch) -> None:
        """The token is a SecretStr and its value is masked by str()/repr() (C5)."""
        monkeypatch.setenv("COACH_MCP_AUTH_TOKEN", "unit-test-bearer-token")
        get_settings.cache_clear()

        settings = get_settings()

        assert isinstance(settings.COACH_MCP_AUTH_TOKEN, SecretStr)
        assert settings.COACH_MCP_AUTH_TOKEN.get_secret_value() == "unit-test-bearer-token"
        assert "unit-test-bearer-token" not in str(settings)
        assert "unit-test-bearer-token" not in repr(settings)
        assert "**********" in repr(settings.COACH_MCP_AUTH_TOKEN)

    def test_env_value_with_trailing_newline_is_trimmed(
        self, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        """Secret Manager injects a trailing newline; h11 rejects it in a header (#393)."""
        monkeypatch.setenv("COACH_MCP_AUTH_TOKEN", "unit-test-bearer-token\n")
        get_settings.cache_clear()

        assert get_settings().COACH_MCP_AUTH_TOKEN.get_secret_value() == "unit-test-bearer-token"

    def test_required_flag_is_env_configurable(self, monkeypatch: pytest.MonkeyPatch) -> None:
        """COACH_MCP_AUTH_REQUIRED is the fail-closed switch on the Cloud Run lane (C3)."""
        monkeypatch.setenv("COACH_MCP_AUTH_REQUIRED", "true")
        get_settings.cache_clear()

        assert get_settings().COACH_MCP_AUTH_REQUIRED is True


class TestValidateMCPAuthConfig:
    """Fail-closed boot guard for an enabled-but-empty MCP token (C3, #467 AC4)."""

    def test_required_with_empty_token_raises(self) -> None:
        """COACH_MCP_AUTH_REQUIRED=true + empty token refuses to boot."""
        with pytest.raises(MCPAuthConfigError, match="COACH_MCP_AUTH_TOKEN"):
            validate_mcp_auth_config(Settings(COACH_MCP_AUTH_REQUIRED=True))

    def test_required_with_token_passes(self) -> None:
        """A required lane with a configured token boots."""
        validate_mcp_auth_config(
            Settings(
                COACH_MCP_AUTH_REQUIRED=True,
                COACH_MCP_AUTH_TOKEN=SecretStr("unit-test-token"),
            )
        )

    def test_not_required_with_empty_token_passes(self) -> None:
        """The dev lane may run unauthenticated (documented dev mode)."""
        validate_mcp_auth_config(Settings())

    def test_error_message_never_echoes_the_token(self) -> None:
        """The failure names the setting only — never secret material (C5)."""
        with pytest.raises(MCPAuthConfigError) as excinfo:
            validate_mcp_auth_config(
                Settings(COACH_MCP_AUTH_REQUIRED=True, COACH_MCP_AUTH_TOKEN=SecretStr(""))
            )

        message = str(excinfo.value)
        assert "MADR-0034" in message
        assert "unit-test" not in message
