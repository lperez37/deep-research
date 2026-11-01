"""Security-sensitive configuration tests."""

import pytest
from pydantic import ValidationError

from deep_research.config import Settings


def test_network_transport_requires_authentication(monkeypatch) -> None:
    monkeypatch.delenv("AUTH_TOKEN", raising=False)
    monkeypatch.delenv("ALLOW_UNAUTHENTICATED_HTTP", raising=False)

    with pytest.raises(ValidationError, match="AUTH_TOKEN is required"):
        Settings(tavily_api_keys="test-key", transport="http")


def test_network_transport_accepts_configured_token(monkeypatch) -> None:
    monkeypatch.delenv("ALLOW_UNAUTHENTICATED_HTTP", raising=False)
    settings = Settings(
        tavily_api_keys="test-key",
        transport="http",
        auth_token="configured-token",
    )
    assert settings.auth_token == "configured-token"


def test_explicit_unauthenticated_http_override(monkeypatch) -> None:
    monkeypatch.delenv("AUTH_TOKEN", raising=False)
    settings = Settings(
        tavily_api_keys="test-key",
        transport="http",
        allow_unauthenticated_http=True,
    )
    assert settings.allow_unauthenticated_http is True


def test_stdio_remains_unauthenticated_by_default(monkeypatch) -> None:
    monkeypatch.delenv("AUTH_TOKEN", raising=False)
    settings = Settings(tavily_api_keys="test-key", transport="stdio")
    assert settings.auth_token == ""


def test_fallback_requires_only_service_url() -> None:
    settings = Settings(
        tavily_api_keys="test-key",
        fallback_enabled=True,
        serp_fallback_url="http://100.119.183.110:8090/",
    )

    assert settings.fallback_enabled is True
    assert settings.serp_fallback_url == "http://100.119.183.110:8090"
    assert settings.serp_fallback_timeout_seconds == 200


def test_fallback_rejects_missing_service_url() -> None:
    with pytest.raises(ValidationError, match="requires SERP_FALLBACK_URL"):
        Settings(tavily_api_keys="test-key", fallback_enabled=True)


@pytest.mark.parametrize("url", [
    "ftp://example.com", "http://user:pass@example.com", "http://example.com/v1",
    "http://example.com?token=secret", "http://example.com#fragment", "http://example.com:bad",
    "http://", "http://example.com:0", "http://exa mple.com",
])
def test_service_url_rejects_non_origins(url) -> None:
    with pytest.raises(ValidationError, match="SERP_FALLBACK_URL"):
        Settings(tavily_api_keys="test-key", serp_fallback_url=url)


@pytest.mark.parametrize("timeout", [0, -1, 601, float("nan"), float("inf")])
def test_invalid_service_timeout(timeout) -> None:
    with pytest.raises(ValidationError, match="SERP_FALLBACK_TIMEOUT_SECONDS"):
        Settings(tavily_api_keys="test-key", serp_fallback_timeout_seconds=timeout)


def test_pruning_can_be_disabled_without_disabling_audit() -> None:
    assert Settings(tavily_api_keys="test-key", audit_retention_days=0).audit_retention_days == 0


def test_zero_credit_configuration_is_allowed() -> None:
    assert Settings(tavily_api_keys="test-key", credits_per_key=0).credits_per_key == 0


@pytest.mark.parametrize(
    ("field", "value", "message"),
    [
        ("session_burst_limit", -1, "SESSION_BURST_LIMIT cannot be negative"),
        (
            "session_burst_window_seconds",
            0,
            "SESSION_BURST_WINDOW_SECONDS must be greater than 0",
        ),
        (
            "session_burst_window_seconds",
            float("nan"),
            "SESSION_BURST_WINDOW_SECONDS must be greater than 0",
        ),
        (
            "session_burst_window_seconds",
            float("inf"),
            "SESSION_BURST_WINDOW_SECONDS must be greater than 0",
        ),
    ],
)
def test_invalid_burst_settings_are_rejected(field, value, message) -> None:
    with pytest.raises(ValidationError, match=message):
        Settings(tavily_api_keys="test-key", **{field: value})
