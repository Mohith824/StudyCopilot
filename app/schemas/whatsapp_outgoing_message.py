"""Validated durable outgoing WhatsApp work and delivery status records."""

from datetime import datetime, timezone
from typing import Literal
from uuid import uuid4

from pydantic import BaseModel, ConfigDict, Field, field_validator, model_validator

from app.services.phone_normalization import normalize_phone


class WhatsAppOutgoingMessage(BaseModel):
    model_config = ConfigDict(extra="ignore")

    outgoing_message_id: str = Field(default_factory=lambda: str(uuid4()))
    source_incoming_message_id: str = Field(min_length=1)
    business_account_id: str = Field(min_length=1)
    receiving_phone_number_id: str = Field(min_length=1)
    recipient_identity_kind: Literal["phone_number", "business_scoped_user_id"]
    recipient_identity_key: str = Field(min_length=1)
    normalized_destination: str | None = None
    conversation_id: str | None = None
    requires_verified_identity: bool = False
    expected_student_id: str | None = None
    message_type: Literal["text"] = "text"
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
