"""WhatsApp settings readiness tests; no external services are contacted."""

from pydantic import SecretStr

from app.config import Settings


def test_whatsapp_configuration_missing_is_not_ready() -> None:
    config = Settings(_env_file=None)

    assert config.whatsapp_configuration_ready() is False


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
