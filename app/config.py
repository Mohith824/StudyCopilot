"""Application settings loaded from environment variables or a local .env file."""

from pydantic import Field, SecretStr
from pydantic_settings import BaseSettings, SettingsConfigDict


class Settings(BaseSettings):
    app_name: str = "StudyPilot"
    app_version: str = "0.1.0"
    app_description: str = "A student productivity assistant backend."
    mongodb_uri: str | None = None
    mongodb_db_name: str = "studypilot"
    whatsapp_access_token: SecretStr | None = None
    whatsapp_phone_number_id: str | None = None
    whatsapp_business_account_id: str | None = None
    whatsapp_verify_token: SecretStr | None = None
    whatsapp_app_secret: SecretStr | None = None
    whatsapp_api_version: str | None = None
    whatsapp_worker_poll_interval_seconds: float = Field(default=1.0, gt=0)
    whatsapp_worker_lease_seconds: int = Field(default=60, ge=1)
    whatsapp_worker_max_attempts: int = Field(default=5, ge=1)
    whatsapp_worker_retry_base_seconds: int = Field(default=2, ge=1)
    whatsapp_worker_retry_max_seconds: int = Field(default=300, ge=1)
    whatsapp_conversation_expiration_seconds: int = Field(default=86_400, ge=1)

    model_config = SettingsConfigDict(env_file=".env", env_file_encoding="utf-8")

    def whatsapp_configuration_ready(self) -> bool:
        """Return whether required WhatsApp settings are present, not connected."""
        required = (
            self.whatsapp_phone_number_id,
            self.whatsapp_business_account_id,
            self.whatsapp_api_version,
        )
        public_values_present = all(value is not None and bool(value.strip()) for value in required)
        secret_values_present = all(
            value is not None and bool(value.get_secret_value().strip())
            for value in (
                self.whatsapp_access_token,
                self.whatsapp_verify_token,
                self.whatsapp_app_secret,
            )
        )
        return public_values_present and secret_values_present


settings = Settings()
