"""WhatsApp settings readiness tests; no external services are contacted."""

from pydantic import SecretStr
import pytest

from app.config import Settings


def test_whatsapp_configuration_missing_is_not_ready() -> None:
    config = Settings(_env_file=None)

    assert config.whatsapp_configuration_ready() is False
    assert config.whatsapp_httpx_trust_env is False


def test_whatsapp_configuration_partial_is_not_ready() -> None:
    config = Settings(
        _env_file=None,
        whatsapp_access_token="test-access-token",
        whatsapp_phone_number_id="phone-id",
        whatsapp_api_version="vXX.X",
    )

    assert config.whatsapp_configuration_ready() is False


def test_whatsapp_configuration_complete_is_ready_but_not_verified() -> None:
    config = Settings(
        _env_file=None,
        whatsapp_access_token="test-access-token",
        whatsapp_phone_number_id="phone-id",
        whatsapp_business_account_id="business-id",
        whatsapp_verify_token="test-verify-token",
        whatsapp_app_secret="test-app-secret",
        whatsapp_api_version="vXX.X",
    )

    assert config.whatsapp_configuration_ready() is True
    assert "test-access-token" not in repr(config.whatsapp_access_token)
    assert "test-verify-token" not in repr(config.whatsapp_verify_token)
    assert "test-app-secret" not in repr(config.whatsapp_app_secret)
    assert isinstance(config.whatsapp_access_token, SecretStr)


def test_ai_is_disabled_and_test_isolation_is_default():
    config = Settings(_env_file=None)
    assert config.ai_enabled is False
    assert config.ai_test_mode is True
    assert config.ai_configuration_ready() is False
    assert config.gemini_model == "gemini-3.5-flash-lite"
    assert config.ai_api_client_age_eligible is False
    assert config.ai_external_data_reviewed is False


def test_ai_key_is_secret_and_configuration_readiness_is_not_a_connection_check():
    config = Settings(
        _env_file=None,
        ai_enabled=True,
        ai_test_mode=True,
        gemini_api_key="synthetic-gemini-key",
    )
    assert config.ai_configuration_ready() is True
    assert "synthetic-gemini-key" not in repr(config.gemini_api_key)
    assert isinstance(config.gemini_api_key, SecretStr)


def test_whatsapp_agent_and_external_ai_gates_are_disabled_by_default():
    config = Settings(_env_file=None, ai_enabled=True, gemini_api_key="synthetic-key")
    assert config.whatsapp_agent_enabled is False
    assert config.whatsapp_agent_external_ai_enabled is False


def test_external_whatsapp_ai_requires_all_independent_live_gates():
    with pytest.raises(ValueError, match="integration to be enabled"):
        Settings(_env_file=None, whatsapp_agent_external_ai_enabled=True)

    with pytest.raises(ValueError, match="AI test mode"):
        Settings(
            _env_file=None,
            whatsapp_agent_enabled=True,
            whatsapp_agent_external_ai_enabled=True,
            whatsapp_runtime_environment="live",
            whatsapp_outgoing_test_mode=False,
            ai_enabled=True,
            ai_test_mode=True,
            gemini_api_key="synthetic-key",
        )

    base = {
        "_env_file": None,
        "whatsapp_agent_enabled": True,
        "whatsapp_agent_external_ai_enabled": True,
        "whatsapp_runtime_environment": "live",
        "whatsapp_outgoing_test_mode": False,
        "ai_enabled": True,
        "ai_test_mode": False,
        "gemini_api_key": "synthetic-key",
    }
    with pytest.raises(ValueError, match="age eligibility"):
        Settings(**base)
    with pytest.raises(ValueError, match="provider data-use and privacy review"):
        Settings(**base, ai_api_client_age_eligible=True)
    reviewed_values = {**base, "ai_api_client_age_eligible": True, "ai_external_data_reviewed": True}
    reviewed = Settings(**reviewed_values)
    assert reviewed.whatsapp_agent_external_ai_enabled is True
