"""Validated, minimal student memory contracts."""

from datetime import datetime, timezone
from typing import Literal
from pydantic import BaseModel, ConfigDict, Field, field_validator, model_validator


class StudentMemorySchema(BaseModel):
    model_config = ConfigDict(extra="forbid", str_strip_whitespace=True)


MemoryKind = Literal[
    "learning_preference", "preferred_study_duration", "subject_preference",
    "difficult_subject", "academic_goal", "relevant_context", "pending_clarification",
]
MemoryProvenance = Literal["explicit_student", "derived_behavior", "authorized_record"]


class StudentMemoryEntry(StudentMemorySchema):
    memory_id: str = Field(min_length=1, max_length=64)
    student_id: str = Field(min_length=1, max_length=64)
    kind: MemoryKind
    value: str = Field(min_length=1, max_length=500)
    subject: str | None = Field(default=None, max_length=120)
    duration_minutes: int | None = Field(default=None, ge=1, le=1440)
    provenance: MemoryProvenance
    source_reference: str = Field(min_length=1, max_length=160)
    confidence: float | None = Field(default=None, ge=0, le=1)
    created_at: datetime
    updated_at: datetime
    expires_at: datetime | None = None
    state_version: int = Field(default=0, ge=0)

    @model_validator(mode="after")
    def valid_provenance(self):
        if self.provenance == "derived_behavior" and self.confidence is None:
            raise ValueError("derived observations require a confidence value")
        if self.kind == "preferred_study_duration" and self.duration_minutes is None:
            raise ValueError("preferred study duration requires duration_minutes")
        return self

    @field_validator("created_at", "updated_at", "expires_at")
    @classmethod
    def aware_utc(cls, value):
        if value is None:
            return value
        if value.tzinfo is None or value.utcoffset() is None:
            raise ValueError("memory timestamps must be timezone-aware")
        return value.astimezone(timezone.utc)


class StudentMemoryCreate(StudentMemorySchema):
    kind: MemoryKind
    value: str = Field(min_length=1, max_length=500)
    subject: str | None = Field(default=None, max_length=120)
    duration_minutes: int | None = Field(default=None, ge=1, le=1440)
    provenance: MemoryProvenance = "explicit_student"
    source_reference: str = Field(min_length=1, max_length=160)
    confidence: float | None = Field(default=None, ge=0, le=1)
    expires_at: datetime | None = None

    @model_validator(mode="after")
    def valid_provenance(self):
        if self.provenance == "derived_behavior" and self.confidence is None:
            raise ValueError("derived observations require a confidence value")
        if self.kind == "preferred_study_duration" and self.duration_minutes is None:
            raise ValueError("preferred study duration requires duration_minutes")
        return self


class StudentMemoryCorrection(StudentMemorySchema):
    value: str | None = Field(default=None, min_length=1, max_length=500)
    subject: str | None = Field(default=None, max_length=120)
    duration_minutes: int | None = Field(default=None, ge=1, le=1440)
    expires_at: datetime | None = None

    @model_validator(mode="after")
    def has_change(self):
        if not self.model_fields_set:
            raise ValueError("at least one memory correction is required")
        if self.expires_at is not None and (self.expires_at.tzinfo is None or self.expires_at.utcoffset() is None):
            raise ValueError("memory expiration must be timezone-aware")
        return self
