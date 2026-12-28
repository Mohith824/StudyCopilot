"""Validated durable outgoing WhatsApp work and delivery status records."""

from datetime import datetime, timezone
from typing import Literal
from uuid import uuid4

from pydantic import BaseModel, ConfigDict, Field, field_validator, model_validator

from app.services.phone_normalization import normalize_phone


class WhatsAppOutgoingMessage(BaseModel):
    model_config = ConfigDict(extra="ignore")

    outgoing_message_id: str = Field(default_factory=lambda: str(uuid4()))
    source_incoming_message_id: str | None = None
    source_type: Literal["incoming_reply", "scheduled_notification"] = "incoming_reply"
    source_event_id: str | None = Field(default=None, min_length=1, max_length=128)
    scheduled_reminder_id: str | None = Field(default=None, max_length=64)
    scheduled_summary_id: str | None = Field(default=None, max_length=64)
    business_account_id: str = Field(min_length=1)
    receiving_phone_number_id: str = Field(min_length=1)
    recipient_identity_kind: Literal["phone_number", "business_scoped_user_id"]
    recipient_identity_key: str = Field(min_length=1)
    normalized_destination: str | None = None
    conversation_id: str | None = None
    requires_verified_identity: bool = False
    expected_student_id: str | None = None
    message_type: Literal["text", "template"] = "text"
    template_name: str | None = None
    template_language_code: str = "en_US"
    template_components: list[dict] | None = None
    reply_content: str = Field(min_length=1, max_length=4096)
    processing_status: Literal[
        "pending", "processing", "accepted", "failed", "delivery_uncertain", "suppressed"
    ] = "pending"
    attempt_count: int = Field(default=0, ge=0)
    lease_expires_at: datetime | None = None
    claim_token: str | None = None
    next_retry_at: datetime | None = None
    meta_message_id: str | None = None
    sanitized_error_code: str | None = Field(default=None, max_length=64)
    sanitized_http_status: int | None = Field(default=None, ge=100, le=599)
    sanitized_meta_error_code: int | None = Field(default=None, ge=-(2**31), le=2**31 - 1)
    sanitized_meta_error_subcode: int | None = Field(default=None, ge=-(2**31), le=2**31 - 1)
    created_at: datetime = Field(default_factory=lambda: datetime.now(timezone.utc))
    updated_at: datetime = Field(default_factory=lambda: datetime.now(timezone.utc))
    dispatched_at: datetime | None = None
    accepted_at: datetime | None = None
    service_window_started_at: datetime | None = None
    synthetic_source: bool = False
    delivery_status: Literal["sent", "delivered", "read", "failed"] | None = None
    delivery_status_at: datetime | None = None
    delivery_status_order: float | None = None

    @field_validator("normalized_destination")
    @classmethod
    def normalize_destination(cls, value: str | None) -> str | None:
        return normalize_phone(value) if value else None

    @field_validator(
        "lease_expires_at", "next_retry_at", "created_at", "updated_at", "dispatched_at",
        "accepted_at", "service_window_started_at", "delivery_status_at",
    )
    @classmethod
    def utc_timestamps(cls, value: datetime | None) -> datetime | None:
        if value is None:
            return None
        if value.tzinfo is None or value.utcoffset() is None:
            raise ValueError("outgoing message timestamps must be timezone-aware")
        return value.astimezone(timezone.utc)

    @model_validator(mode="after")
    def validate_destination(self):
        if self.source_type == "incoming_reply" and not self.source_incoming_message_id:
            raise ValueError("incoming replies require a real incoming message ID")
        if self.source_type == "scheduled_notification":
            if self.source_incoming_message_id is not None or not self.source_event_id:
                raise ValueError("scheduled notifications require a source event ID and no incoming message ID")
            if bool(self.scheduled_reminder_id) == bool(self.scheduled_summary_id):
                raise ValueError("scheduled notifications must reference exactly one reminder or academic summary")
        elif self.scheduled_reminder_id is not None or self.scheduled_summary_id is not None:
            raise ValueError("incoming replies cannot carry scheduled record references")
        if self.message_type == "template" and not self.template_name:
            raise ValueError("template messages require a template name")
        if self.recipient_identity_kind == "phone_number":
            if not self.normalized_destination or self.recipient_identity_key != self.normalized_destination:
                raise ValueError("phone recipient identity must match its normalized destination")
        elif self.normalized_destination is not None:
            if self.recipient_identity_key == self.normalized_destination:
                raise ValueError("business-scoped IDs cannot be used as phone destinations")
        if self.requires_verified_identity and not self.expected_student_id:
            raise ValueError("verified-identity dispatch requires an expected student ID")
        return self


class WhatsAppRoutingResult(BaseModel):
    source_incoming_message_id: str
    receiving_phone_number_id: str
    outcome: Literal["reply", "no_reply"]
    outgoing_message_id: str | None = None
    conversation_id: str | None = None
    sanitized_reason: str | None = None
