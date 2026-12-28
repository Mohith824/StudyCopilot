"""Application settings loaded from environment variables or a local .env file."""

import re
from typing import Literal

from pydantic import Field, SecretStr, model_validator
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
    whatsapp_httpx_trust_env: bool = False
    whatsapp_worker_poll_interval_seconds: float = Field(default=1.0, gt=0)
    whatsapp_worker_lease_seconds: int = Field(default=60, ge=1)
    whatsapp_worker_max_attempts: int = Field(default=5, ge=1)
    whatsapp_worker_retry_base_seconds: int = Field(default=2, ge=1)
    whatsapp_worker_retry_max_seconds: int = Field(default=300, ge=1)
    whatsapp_conversation_expiration_seconds: int = Field(default=86_400, ge=1)
    whatsapp_automatic_replies_enabled: bool = False
    whatsapp_live_outgoing_delivery_enabled: bool = False
    whatsapp_outgoing_test_mode: bool = True
    whatsapp_outgoing_recipient_allowlist: str = ""
    whatsapp_outgoing_worker_poll_interval_seconds: float = Field(default=1.0, gt=0)
    whatsapp_outgoing_worker_lease_seconds: int = Field(default=60, ge=1)
    whatsapp_outgoing_worker_max_attempts: int = Field(default=5, ge=1)
    whatsapp_outgoing_retry_base_seconds: int = Field(default=10, ge=1)
    whatsapp_outgoing_retry_max_seconds: int = Field(default=300, ge=1)
    whatsapp_support_contact: str | None = None
    whatsapp_runtime_environment: Literal["test", "live"] = "test"
    whatsapp_live_database_name: str | None = None
    whatsapp_live_delivery_operator_confirmed: bool = False
    # WhatsApp-to-agent routing is an independent, fail-closed feature gate.
    whatsapp_agent_enabled: bool = False
    # Separate consent gate for sending non-synthetic WhatsApp text to an external LLM.
    whatsapp_agent_external_ai_enabled: bool = False
    ai_enabled: bool = False
    ai_provider: str = "gemini"
    ai_test_mode: bool = True
    ai_api_client_age_eligible: bool = False
    ai_external_data_reviewed: bool = False
    gemini_api_key: SecretStr | None = None
    gemini_model: str = "gemini-3.5-flash-lite"
    ai_request_timeout_seconds: float = Field(default=20.0, gt=0, le=120)
    ai_max_retries: int = Field(default=1, ge=0, le=5)
    ai_max_output_tokens: int = Field(default=512, ge=32, le=8192)
    agent_memory_turn_limit: int = Field(default=6, ge=1, le=12)
    agent_memory_retention_days: int = Field(default=90, ge=1, le=3650)
    agent_memory_max_entries: int = Field(default=100, ge=1, le=1000)
    agent_memory_context_limit: int = Field(default=8, ge=1, le=50)
    adaptive_observation_window_days: int = Field(default=90, ge=7, le=3650)
    adaptive_half_life_days: int = Field(default=30, ge=1, le=365)
    adaptive_min_session_samples: int = Field(default=3, ge=2, le=100)
    adaptive_min_completion_samples: int = Field(default=5, ge=2, le=500)
    adaptive_max_adjustment_percent: int = Field(default=20, ge=1, le=40)
    academic_recommendation_limit: int = Field(default=5, ge=1, le=20)
    scheduler_poll_interval_seconds: float = Field(default=2.0, gt=0, le=300)
    scheduler_job_batch_size: int = Field(default=25, ge=1, le=500)
    scheduler_max_attempts: int = Field(default=5, ge=1, le=20)
    scheduler_lease_seconds: int = Field(default=60, ge=5, le=3600)
    scheduler_retry_base_seconds: int = Field(default=10, ge=1)
    scheduler_retry_max_seconds: int = Field(default=900, ge=1)
    reminder_assignment_lead_minutes: int = Field(default=1440, ge=1, le=10080)
    reminder_exam_lead_minutes: str = "4320,1440"
    reminder_study_session_lead_minutes: int = Field(default=15, ge=1, le=1440)
    reminder_date_only_local_time: str = "09:00"
    reminder_catchup_window_minutes: int = Field(default=120, ge=1, le=10080)
    reminder_template_name: str = ""
    reminder_template_language: str = "en_US"
    academic_summary_catchup_window_minutes: int = Field(default=120, ge=1, le=10080)
    daily_briefing_template_name: str = ""
    weekly_summary_template_name: str = ""
    academic_summary_template_language: str = "en_US"

    model_config = SettingsConfigDict(env_file=".env", env_file_encoding="utf-8")

    @model_validator(mode="after")
    def prevent_test_live_configuration_mix(self):
        if self.whatsapp_runtime_environment == "test":
            if self.whatsapp_live_outgoing_delivery_enabled:
                raise ValueError("live outgoing delivery cannot be enabled in test environment")
            if not self.whatsapp_outgoing_test_mode:
                raise ValueError("test environment must keep WhatsApp outgoing test mode enabled")
            if self.whatsapp_live_delivery_operator_confirmed:
                raise ValueError("live delivery confirmation cannot be set in test environment")
        elif self.whatsapp_outgoing_test_mode:
            raise ValueError("live environment cannot use WhatsApp outgoing test mode")
        if self.whatsapp_agent_external_ai_enabled:
            if not self.whatsapp_agent_enabled:
                raise ValueError("external WhatsApp AI requires the WhatsApp agent integration to be enabled")
            if self.whatsapp_runtime_environment != "live":
                raise ValueError("external WhatsApp AI requires an explicitly live runtime environment")
            if self.ai_test_mode:
                raise ValueError("external WhatsApp AI cannot run in AI test mode")
            if not self.ai_api_client_age_eligible:
                raise ValueError("external WhatsApp AI requires verified Gemini API Client age eligibility")
            if not self.ai_external_data_reviewed:
                raise ValueError("external WhatsApp AI requires completed provider data-use and privacy review")
            if not self.ai_configuration_ready():
                raise ValueError("external WhatsApp AI requires complete AI provider configuration")
        if self.whatsapp_live_outgoing_delivery_enabled:
            if not self.whatsapp_automatic_replies_enabled:
                raise ValueError("live delivery requires automatic replies to be explicitly enabled")
            if not self.whatsapp_live_delivery_operator_confirmed:
                raise ValueError("live delivery requires explicit operator confirmation")
            if not self.mongodb_uri:
                raise ValueError("live delivery requires an explicitly configured database URI")
            if not self.whatsapp_live_database_name or self.mongodb_db_name != self.whatsapp_live_database_name:
                raise ValueError("live delivery database name must match the explicit live database name")
            if not all((self.whatsapp_phone_number_id, self.whatsapp_business_account_id, self.whatsapp_api_version)):
                raise ValueError("live delivery requires the WhatsApp account and API configuration")
            if self.whatsapp_access_token is None or not self.whatsapp_access_token.get_secret_value().strip():
                raise ValueError("live delivery requires an access token")
            recipients = [
                value.strip().removeprefix("+")
                for value in self.whatsapp_outgoing_recipient_allowlist.split(",")
                if value.strip()
            ]
            if not recipients or not all(re.fullmatch(r"[1-9]\d{7,14}", value) for value in recipients):
                raise ValueError("live delivery requires a valid explicit recipient allowlist")
        if not self.ai_provider.strip():
            raise ValueError("AI_PROVIDER must not be empty")
        if not self.gemini_model.strip():
            raise ValueError("GEMINI_MODEL must not be empty")
        return self

    def ai_configuration_ready(self) -> bool:
        """Check AI provider settings without contacting the provider."""
        return bool(
            self.ai_enabled
            and self.ai_provider.strip().lower() == "gemini"
            and self.gemini_api_key is not None
            and self.gemini_api_key.get_secret_value().strip()
            and self.gemini_model.strip()
        )

    def live_outgoing_configuration_ready(self) -> bool:
        """Check explicit operator, database, scope, and recipient live gates."""
        allowlist = [
            value.strip()
            for value in self.whatsapp_outgoing_recipient_allowlist.split(",")
            if value.strip()
        ]
        normalized_allowlist = [value.removeprefix("+") for value in allowlist]
        required_text = (
            self.whatsapp_phone_number_id,
            self.whatsapp_business_account_id,
            self.whatsapp_api_version,
        )
        token = self.whatsapp_access_token
        return bool(
            self.whatsapp_runtime_environment == "live"
            and self.whatsapp_automatic_replies_enabled
            and self.whatsapp_live_outgoing_delivery_enabled
            and not self.whatsapp_outgoing_test_mode
            and self.whatsapp_live_delivery_operator_confirmed
            and self.mongodb_uri
            and self.whatsapp_live_database_name
            and self.mongodb_db_name == self.whatsapp_live_database_name
            and all(value and value.strip() for value in required_text)
            and token is not None
            and token.get_secret_value().strip()
            and bool(allowlist)
            and all(re.fullmatch(r"[1-9]\d{7,14}", value) for value in normalized_allowlist)
        )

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
