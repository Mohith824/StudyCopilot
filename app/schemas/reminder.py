"""Validated internal reminder, preference, and scheduler job schemas."""

from datetime import datetime, time, timezone
from typing import Literal
from bson import ObjectId

from pydantic import BaseModel, ConfigDict, Field, field_validator, model_validator


class ReminderSchema(BaseModel):
    model_config = ConfigDict(extra="forbid", str_strip_whitespace=True)


ReminderType = Literal["assignment", "exam", "study_session", "custom", "overdue_work"]
ReminderStatus = Literal["scheduled", "queued", "suppressed", "accepted", "delivered", "failed", "cancelled", "expired"]


class StoredReminder(ReminderSchema):
    database_id: str | None = Field(default=None, alias="_id", exclude=True)
    reminder_id: str = Field(min_length=1, max_length=64)
    student_id: str = Field(min_length=1, max_length=64)
    event_key: str = Field(min_length=1, max_length=128)
    reminder_type: ReminderType
    source_record_id: str | None = Field(default=None, max_length=64)
    source_record_type: Literal["task", "assignment", "exam", "study_session", "custom"] | None = None
    source_due_date: str | None = Field(default=None, pattern=r"^\d{4}-\d{2}-\d{2}$")
    source_due_time: str | None = Field(default=None, pattern=r"^\d{2}:\d{2}(?::\d{2}(?:\.\d{1,6})?)?$")
    title: str = Field(min_length=1, max_length=200)
    content: str = Field(min_length=1, max_length=500)
    remind_at: datetime
    event_at: datetime | None = None
    status: ReminderStatus = "scheduled"
    suppression_reason: str | None = Field(default=None, max_length=64)
    created_at: datetime
    updated_at: datetime

    applied_operation_ids: list[str] = Field(default_factory=list, exclude=True)

    @field_validator("student_id", mode="before")
    @classmethod
    def mongo_owner_to_string(cls, value):
        # Mongo stores ownership as BSON ObjectId; API/internal schemas expose
        # its stable string form just like the academic response schemas.
        return str(value) if isinstance(value, ObjectId) else value

    @field_validator("database_id", mode="before")
    @classmethod
    def mongo_id_to_string(cls, value):
        return str(value) if isinstance(value, ObjectId) else value

    @field_validator("remind_at", "event_at", "created_at", "updated_at")
    @classmethod
    def utc_aware(cls, value):
        if value is not None:
            if value.tzinfo is None or value.utcoffset() is None:
                raise ValueError("reminder timestamps must include a timezone")
            return value.astimezone(timezone.utc)
        return value


class ReminderPreferences(ReminderSchema):
    database_id: str | None = Field(default=None, alias="_id", exclude=True)
    student_id: str = Field(min_length=1, max_length=64)
    opted_in: bool = False
    reminder_types: list[ReminderType] = Field(default_factory=lambda: ["assignment", "exam", "study_session", "custom", "overdue_work"])
    preferred_start: time = time(8, 0)
    preferred_end: time = time(20, 0)
    quiet_start: time | None = None
    quiet_end: time | None = None
    daily_briefing_enabled: bool = False
    daily_briefing_local_time: time = time(8, 0)
    weekly_summary_enabled: bool = False
    weekly_summary_day: int = Field(default=0, ge=0, le=6)
    weekly_summary_local_time: time = time(9, 0)
    timezone: str = "Asia/Kolkata"
    updated_at: datetime

    @field_validator("student_id", mode="before")
    @classmethod
    def preference_owner_to_string(cls, value):
        return str(value) if isinstance(value, ObjectId) else value

    @field_validator("database_id", mode="before")
    @classmethod
    def preference_mongo_id_to_string(cls, value):
        return str(value) if isinstance(value, ObjectId) else value

    @model_validator(mode="after")
    def valid_hours(self):
        if self.preferred_start >= self.preferred_end:
            raise ValueError("preferred notification hours must be within one day")
        if (self.quiet_start is None) != (self.quiet_end is None):
            raise ValueError("quiet hours require both start and end")
        return self

    @field_validator("updated_at")
    @classmethod
    def utc_updated_at(cls, value):
        if value.tzinfo is None or value.utcoffset() is None:
            raise ValueError("preference timestamp must include a timezone")
        return value.astimezone(timezone.utc)

    @field_validator("timezone")
    @classmethod
    def valid_timezone(cls, value):
        from zoneinfo import ZoneInfo, ZoneInfoNotFoundError

        try:
            ZoneInfo(value)
        except (ZoneInfoNotFoundError, ValueError) as exc:
            raise ValueError("timezone must be a valid IANA timezone") from exc
        return value


class SchedulerJob(ReminderSchema):
    job_id: str = Field(min_length=1, max_length=64)
    job_key: str = Field(min_length=1, max_length=128)
    reminder_id: str | None = Field(default=None, min_length=1, max_length=64)
    student_id: str = Field(min_length=1, max_length=64)
    job_type: Literal["reminder", "daily_briefing", "weekly_summary"] = "reminder"
    summary_type: Literal["daily_briefing", "weekly_summary"] | None = None
    period_start: str | None = Field(default=None, pattern=r"^\d{4}-\d{2}-\d{2}$")
    due_at: datetime
    status: Literal["pending", "processing", "completed", "failed", "expired"] = "pending"
    attempt_count: int = Field(default=0, ge=0)
    next_attempt_at: datetime | None = None
    worker_id: str | None = None
    claim_token: str | None = None
    lease_expires_at: datetime | None = None
    sanitized_error_code: str | None = Field(default=None, max_length=64)
    created_at: datetime
    updated_at: datetime

    @model_validator(mode="after")
    def validate_job_payload(self):
        if self.job_type == "reminder" and self.reminder_id is None:
            raise ValueError("reminder jobs require a reminder ID")
        if self.job_type in {"daily_briefing", "weekly_summary"} and (self.summary_type != self.job_type or not self.period_start):
            raise ValueError("summary jobs require matching type and reporting period")
        return self

    @field_validator("due_at", "next_attempt_at", "lease_expires_at", "created_at", "updated_at")
    @classmethod
    def utc_job_times(cls, value):
        if value is not None:
            if value.tzinfo is None or value.utcoffset() is None:
                raise ValueError("job timestamps must include a timezone")
            return value.astimezone(timezone.utc)
        return value
