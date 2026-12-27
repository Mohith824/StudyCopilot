"""Validated WhatsApp Cloud API webhook payload models."""

from datetime import datetime, timezone
from typing import Literal

from pydantic import BaseModel, ConfigDict, Field, field_validator


class WhatsAppModel(BaseModel):
    model_config = ConfigDict(extra="allow")


class WhatsAppText(WhatsAppModel):
    body: str


class WhatsAppMessage(WhatsAppModel):
    id: str
    type: str
    from_: str | None = Field(default=None, alias="from")
    timestamp: str | None = None
    user_id: str | None = None
    from_user_id: str | None = None
    text: WhatsAppText | None = None


class WhatsAppStatus(WhatsAppModel):
    id: str
    status: str
    recipient_id: str | None = None
    timestamp: str | None = None


class WhatsAppMetadata(WhatsAppModel):
    phone_number_id: str | None = None
    display_phone_number: str | None = None


class WhatsAppContact(WhatsAppModel):
    wa_id: str | None = None
    user_id: str | None = None


class WhatsAppValue(WhatsAppModel):
    metadata: WhatsAppMetadata | None = None
    contacts: list[WhatsAppContact] = Field(default_factory=list)
    messages: list[WhatsAppMessage] = Field(default_factory=list)
    statuses: list[WhatsAppStatus] = Field(default_factory=list)


class WhatsAppChange(WhatsAppModel):
    value: WhatsAppValue
    field: str | None = None


class WhatsAppEntry(WhatsAppModel):
    id: str | None = None
    changes: list[WhatsAppChange] = Field(default_factory=list)


class WhatsAppWebhookPayload(WhatsAppModel):
    object: str
    entry: list[WhatsAppEntry] = Field(default_factory=list)


class IncomingWhatsAppMessage(BaseModel):
    message_id: str
    business_account_id: str | None = None
    sender_phone_number: str | None = None
    business_scoped_user_id: str | None = None
    message_type: str
    text_content: str | None = None
    timestamp: str | None = None
    receiving_phone_number_id: str | None = None
    identity_conflict: bool = False


class StoredWhatsAppIncomingMessage(BaseModel):
    """Minimal validated durable record for an authenticated incoming message."""

    whatsapp_message_id: str = Field(min_length=1)
    business_account_id: str | None = None
    sender_phone_number: str | None = None
    business_scoped_user_id: str | None = None
    receiving_phone_number_id: str = Field(min_length=1)
    message_type: str = Field(min_length=1)
    text_content: str | None = None
    original_message_timestamp: datetime | None = None
    received_at: datetime = Field(default_factory=lambda: datetime.now(timezone.utc))
    processing_status: Literal["received", "processing", "completed", "failed"] = "received"
    attempt_count: int = Field(default=0, ge=0)
    processing_lease_expires_at: datetime | None = None
    claim_token: str | None = None
    worker_id: str | None = None
    next_retry_at: datetime | None = None
    completed_at: datetime | None = None
    error_info: str | None = Field(default=None, max_length=64)
    identification_status: Literal[
        "not_attempted",
        "existing_student_profile_match",
        "unknown_student",
        "missing_sender_identity",
        "identity_conflict_or_ambiguity",
    ] = "not_attempted"
    matched_student_id: str | None = None
    identity_linkage_status: Literal["unverified", "verified"] = "unverified"
    identity_conflict: bool = False
    source_authenticated: bool = False
    routing_status: Literal["not_attempted", "reply", "no_reply"] = "not_attempted"
    routing_outgoing_message_id: str | None = None
    routing_sanitized_reason: str | None = Field(default=None, max_length=64)
    synthetic_source: bool = False

    @field_validator(
        "original_message_timestamp",
        "received_at",
        "processing_lease_expires_at",
        "next_retry_at",
        "completed_at",
    )
    @classmethod
    def require_utc_aware(cls, value: datetime | None) -> datetime | None:
        if value is not None:
            if value.tzinfo is None or value.utcoffset() is None:
                raise ValueError("message timestamps must be timezone-aware")
            return value.astimezone(timezone.utc)
        return value


class WhatsAppDeliveryStatus(BaseModel):
    message_id: str
    status: str
    business_account_id: str | None = None
    recipient_phone_number: str | None = None
    timestamp: str | None = None
    receiving_phone_number_id: str | None = None
