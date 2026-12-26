"""Validated records for operator-approved WhatsApp identity linkages."""

from datetime import datetime, timezone
from typing import Literal
from uuid import uuid4

from pydantic import BaseModel, ConfigDict, Field, field_validator, model_validator

from app.services.phone_normalization import normalize_phone


class WhatsAppStudentIdentityLink(BaseModel):
    model_config = ConfigDict(extra="ignore")

    identity_linkage_id: str = Field(default_factory=lambda: str(uuid4()), min_length=1)
    student_id: str = Field(min_length=1)
    business_account_id: str = Field(min_length=1)
    receiving_phone_number_id: str = Field(min_length=1)
    identity_kind: Literal["phone_number", "business_scoped_user_id"]
    identity_key: str = Field(min_length=1)
    business_scoped_user_id: str | None = None
    normalized_sender_phone_number: str | None = None
    verification_status: Literal["verified", "revoked"] = "verified"
    verification_method: Literal["manual_operator"] = "manual_operator"
    verification_reference: str = Field(min_length=4, max_length=100, pattern=r"^[A-Za-z0-9._:/-]+$")
    verified_at: datetime | None = None
    created_at: datetime = Field(default_factory=lambda: datetime.now(timezone.utc))
    updated_at: datetime = Field(default_factory=lambda: datetime.now(timezone.utc))
    revoked_at: datetime | None = None
    revalidate_at: datetime | None = None
    is_active: bool = True

    @field_validator("normalized_sender_phone_number")
    @classmethod
    def normalize_sender_phone(cls, value: str | None) -> str | None:
        return normalize_phone(value) if value else None

    @field_validator("verified_at", "created_at", "updated_at", "revoked_at", "revalidate_at")
    @classmethod
    def require_utc_aware(cls, value: datetime | None) -> datetime | None:
        if value is None:
            return None
        if value.tzinfo is None or value.utcoffset() is None:
            raise ValueError("identity linkage timestamps must be timezone-aware")
        return value.astimezone(timezone.utc)

    @model_validator(mode="after")
    def validate_identity_and_status(self):
        if self.identity_kind == "phone_number":
            if not self.normalized_sender_phone_number or self.identity_key != self.normalized_sender_phone_number:
                raise ValueError("phone identity key must match its normalized sender phone")
            if self.business_scoped_user_id is not None:
                raise ValueError("phone identity cannot use a business-scoped user ID as its key")
        elif not self.business_scoped_user_id or self.identity_key != self.business_scoped_user_id:
            raise ValueError("business-scoped identity key must match its scoped user ID")

        if self.verification_status == "verified":
            if self.verified_at is None or self.revoked_at is not None:
                raise ValueError("verified identities require verified_at and cannot have revoked_at")
        else:
            if self.revoked_at is None or self.is_active:
                raise ValueError("revoked identities require revoked_at and must be inactive")
        return self


class WhatsAppIdentityReview(BaseModel):
    """Safe summary shown to the local operator before approval."""

    message_id: str
    student_id: str
    business_account_id: str
    receiving_phone_number_id: str
    identity_kind: Literal["phone_number", "business_scoped_user_id"]
    normalized_sender_phone_number: str | None = None
    phone_matches_student_profile: bool
    verification_reference: str
    revalidate_at: datetime | None = None
