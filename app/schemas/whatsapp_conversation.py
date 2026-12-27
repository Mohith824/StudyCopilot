"""Validated schemas for persistent WhatsApp conversation state."""

from datetime import datetime, timezone
from enum import StrEnum
from typing import Literal
from uuid import uuid4

from pydantic import BaseModel, ConfigDict, Field, field_validator, model_validator

from app.services.phone_normalization import normalize_phone


class ConversationState(StrEnum):
    NEW = "new"
    AWAITING_NAME = "awaiting_name"
    AWAITING_DEPARTMENT = "awaiting_department"
    AWAITING_SEMESTER = "awaiting_semester"
    AWAITING_SUBJECTS = "awaiting_subjects"
    AWAITING_STUDY_PREFERENCES = "awaiting_study_preferences"
    AWAITING_CONFIRMATION = "awaiting_confirmation"
    COMPLETED = "completed"
    CANCELLED = "cancelled"
    EXPIRED = "expired"


class TemporaryRegistrationData(BaseModel):
    """Temporary conversation data; it does not write to student profiles."""

    model_config = ConfigDict(extra="forbid")

    name: str | None = Field(default=None, max_length=100)
    department: str | None = Field(default=None, max_length=100)
    semester: int | None = Field(default=None, ge=1, le=12)
    subjects: list[str] = Field(default_factory=list, max_length=30)
    study_preferences: dict[str, str] = Field(default_factory=dict)
    study_preferences_step: Literal["study_start", "study_end", "language", "timezone"] = "study_start"
    defaults_used: list[str] = Field(default_factory=list, max_length=4)


class ConversationIdentity(BaseModel):
    """Scoped identity inputs used to find one active conversation."""

    model_config = ConfigDict(extra="forbid")

    business_account_id: str = Field(min_length=1)
    receiving_phone_number_id: str = Field(min_length=1)
    sender_phone_number: str | None = None
    business_scoped_user_id: str | None = None
    identity_kind: Literal["phone_number", "business_scoped_user_id"]
    identity_key: str = Field(min_length=1)
    linked_student_id: str | None = None
    identity_linkage_status: Literal["unverified", "verified"] = "unverified"

    @field_validator("sender_phone_number")
    @classmethod
    def normalized_sender_phone(cls, value: str | None) -> str | None:
        return normalize_phone(value) if value else None

    @model_validator(mode="after")
    def check_identity_scope(self):
        if self.identity_kind == "business_scoped_user_id":
            if not self.business_scoped_user_id or self.identity_key != self.business_scoped_user_id:
                raise ValueError("business-scoped identity key must match the scoped user ID")
        elif self.identity_kind == "phone_number":
            if not self.sender_phone_number or self.identity_key != self.sender_phone_number:
                raise ValueError("phone identity key must match the normalized sender phone")
        else:
            raise ValueError("unsupported conversation identity kind")
        if self.linked_student_id and self.identity_linkage_status != "verified":
            raise ValueError("only verified student linkages may be stored on a conversation")
        return self


class ProcessedConversationMessage(BaseModel):
    message_id: str
    previous_state: ConversationState
    current_state: ConversationState
    reply_text: str
    registration_completed: bool = False
    message_timestamp: datetime | None = None

    @field_validator("message_timestamp")
    @classmethod
    def utc_message_timestamp(cls, value: datetime | None) -> datetime | None:
        if value is None:
            return None
        if value.tzinfo is None or value.utcoffset() is None:
            raise ValueError("message timestamps must be timezone-aware")
        return value.astimezone(timezone.utc)


class WhatsAppConversation(BaseModel):
    """Persisted conversation, including internal identity dedupe fields."""

    model_config = ConfigDict(extra="ignore")

    conversation_id: str = Field(default_factory=lambda: str(uuid4()))
    business_account_id: str = Field(min_length=1)
    receiving_phone_number_id: str = Field(min_length=1)
    sender_phone_number: str | None = None
    business_scoped_user_id: str | None = None
    identity_kind: Literal["phone_number", "business_scoped_user_id"]
    identity_key: str = Field(min_length=1)
    linked_student_id: str | None = None
    identity_linkage_status: Literal["unverified", "verified"] = "unverified"
    current_state: ConversationState = ConversationState.NEW
    temporary_registration_data: TemporaryRegistrationData = Field(default_factory=TemporaryRegistrationData)
    created_at: datetime = Field(default_factory=lambda: datetime.now(timezone.utc))
    updated_at: datetime = Field(default_factory=lambda: datetime.now(timezone.utc))
    expires_at: datetime
    state_version: int = Field(default=0, ge=0)
    last_processed_message_id: str | None = None
    processed_message_ids: list[str] = Field(default_factory=list)
    processed_message_results: list[ProcessedConversationMessage] = Field(default_factory=list)
    last_processed_message_timestamp: datetime | None = None
    is_active: bool = True
    finalization_status: Literal["not_started", "in_progress", "completed"] = "not_started"
    finalization_operation_id: str | None = None
    finalization_message_id: str | None = None

    @field_validator("sender_phone_number")
    @classmethod
    def normalized_sender_phone(cls, value: str | None) -> str | None:
        return normalize_phone(value) if value else None

    @field_validator("created_at", "updated_at", "expires_at", "last_processed_message_timestamp")
    @classmethod
    def require_utc_aware(cls, value: datetime | None) -> datetime | None:
        if value is None:
            return None
        if value.tzinfo is None or value.utcoffset() is None:
            raise ValueError("conversation timestamps must be timezone-aware")
        return value.astimezone(timezone.utc)

    @model_validator(mode="after")
    def check_identity_linkage(self):
        if self.linked_student_id and self.identity_linkage_status != "verified":
            raise ValueError("only verified student linkages may be stored on a conversation")
        if self.identity_kind == "business_scoped_user_id":
            if not self.business_scoped_user_id or self.identity_key != self.business_scoped_user_id:
                raise ValueError("business-scoped identity key must match the scoped user ID")
        elif self.identity_kind == "phone_number":
            if not self.sender_phone_number or self.identity_key != self.sender_phone_number:
                raise ValueError("phone identity key must match the normalized sender phone")
        else:
            raise ValueError("unsupported conversation identity kind")
        return self
