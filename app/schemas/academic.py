"""Validated internal contracts for academic records."""

from datetime import date, datetime, time, timezone
from typing import Literal

from pydantic import BaseModel, ConfigDict, Field, field_validator, model_validator

AcademicRecordType = Literal["task", "assignment"]
AcademicStatus = Literal["pending", "in_progress", "completed"]
AcademicPriority = Literal["low", "medium", "high"]


class AcademicSchema(BaseModel):
    model_config = ConfigDict(extra="forbid", str_strip_whitespace=True)


class AcademicRecordCreate(AcademicSchema):
    title: str = Field(min_length=1, max_length=200)
    description: str | None = Field(default=None, max_length=2000)
    subject: str | None = Field(default=None, max_length=120)
    due_date: date | None = None
    due_time: time | None = None
    estimated_study_minutes: int | None = Field(default=None, ge=1, le=1440)
    priority: AcademicPriority = "medium"


class AcademicRecordUpdate(AcademicSchema):
    title: str | None = Field(default=None, min_length=1, max_length=200)
    description: str | None = Field(default=None, max_length=2000)
    subject: str | None = Field(default=None, max_length=120)
    due_date: date | None = None
    due_time: time | None = None
    estimated_study_minutes: int | None = Field(default=None, ge=1, le=1440)
    priority: AcademicPriority | None = None
    status: Literal["pending", "in_progress"] | None = None

    @model_validator(mode="after")
    def require_change(self):
        if not self.model_fields_set:
            raise ValueError("at least one update field is required")
        for field in ("title", "priority", "status"):
            if field in self.model_fields_set and getattr(self, field) is None:
                raise ValueError(f"{field} may not be cleared")
        return self


class AcademicRecordResponse(AcademicSchema):
    id: str
    student_id: str
    record_type: AcademicRecordType
    title: str
    description: str | None = None
    subject: str | None = None
    due_date: date | None = None
    due_time: time | None = None
    estimated_study_minutes: int | None = None
    priority: AcademicPriority
    status: AcademicStatus
    created_at: datetime
    updated_at: datetime
    completed_at: datetime | None = None
    is_deleted: bool = False

    @field_validator("created_at", "updated_at", "completed_at")
    @classmethod
    def utc_timestamps(cls, value: datetime | None) -> datetime | None:
        if value is not None:
            if value.tzinfo is None or value.utcoffset() is None:
                raise ValueError("timestamps must be timezone-aware")
            return value.astimezone(timezone.utc)
        return value


class ExamCreate(AcademicSchema):
    subject: str = Field(min_length=1, max_length=120)
    title: str = Field(min_length=1, max_length=200)
    exam_date: date
    exam_time: time | None = None
    syllabus_topics: list[str] = Field(default_factory=list, max_length=100)
    estimated_preparation_minutes: int | None = Field(default=None, ge=1, le=100_000)
    preparation_status: Literal["not_started", "in_progress", "ready"] = "not_started"

    @field_validator("exam_time")
    @classmethod
    def local_wall_clock_time(cls, value: time | None) -> time | None:
        # Exam dates and times are stored as student-local wall-clock values.
        # Model/provider JSON may decorate an unqualified time with Z; that
        # decoration is not an exam timezone and must not shift the clock.
        return value.replace(tzinfo=None) if value is not None else None


class ExamUpdate(AcademicSchema):
    subject: str | None = Field(default=None, min_length=1, max_length=120)
    title: str | None = Field(default=None, min_length=1, max_length=200)
    exam_date: date | None = None
    exam_time: time | None = None
    syllabus_topics: list[str] | None = Field(default=None, max_length=100)
    estimated_preparation_minutes: int | None = Field(default=None, ge=1, le=100_000)
    preparation_status: Literal["not_started", "in_progress", "ready"] | None = None

    @field_validator("exam_time")
    @classmethod
    def local_wall_clock_time(cls, value: time | None) -> time | None:
        return value.replace(tzinfo=None) if value is not None else None

    @model_validator(mode="after")
    def require_change(self):
        if not self.model_fields_set:
            raise ValueError("at least one update field is required")
        for field in ("subject", "title", "exam_date", "preparation_status"):
            if field in self.model_fields_set and getattr(self, field) is None:
                raise ValueError(f"{field} may not be cleared")
        return self


class ExamResponse(AcademicSchema):
    id: str
    student_id: str
    subject: str
    title: str
    exam_date: date
    exam_time: time | None = None
    timezone: str = "Asia/Kolkata"
    syllabus_topics: list[str] = Field(default_factory=list)
    estimated_preparation_minutes: int | None = None
    preparation_status: Literal["not_started", "in_progress", "ready"]
    days_remaining: int
    created_at: datetime
    updated_at: datetime
    is_deleted: bool = False

    @field_validator("exam_time")
    @classmethod
    def local_wall_clock_time(cls, value: time | None) -> time | None:
        return value.replace(tzinfo=None) if value is not None else None

    @field_validator("created_at", "updated_at")
    @classmethod
    def utc_timestamps(cls, value: datetime) -> datetime:
        if value.tzinfo is None or value.utcoffset() is None:
            raise ValueError("timestamps must be timezone-aware")
        return value.astimezone(timezone.utc)
