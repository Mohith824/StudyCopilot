"""Validated daily briefing and weekly academic summary contracts."""

from datetime import date, datetime, time, timezone
from typing import Literal

from pydantic import BaseModel, ConfigDict, Field, field_validator, model_validator
from bson import ObjectId

from app.schemas.study_plan import PlannedSession
from app.schemas.adaptive_learning import AcademicRecommendation


class SummarySchema(BaseModel):
    model_config = ConfigDict(extra="forbid", str_strip_whitespace=True)


class AcademicSummaryPreferences(SummarySchema):
    student_id: str = Field(min_length=1, max_length=64)
    daily_briefing_enabled: bool = False
    daily_briefing_local_time: time = time(8, 0)
    weekly_summary_enabled: bool = False
    weekly_summary_day: int = Field(default=0, ge=0, le=6)
    weekly_summary_local_time: time = time(9, 0)
    preferred_start: time = time(8, 0)
    preferred_end: time = time(20, 0)
    quiet_start: time | None = None
    quiet_end: time | None = None
    timezone: str = Field(default="Asia/Kolkata", min_length=1, max_length=80)
    updated_at: datetime

    @model_validator(mode="after")
    def valid_notification_windows(self):
        if self.preferred_start >= self.preferred_end:
            raise ValueError("preferred notification hours must be within one day")
        if (self.quiet_start is None) != (self.quiet_end is None):
            raise ValueError("quiet hours require both start and end")
        return self

    @field_validator("timezone")
    @classmethod
    def valid_timezone(cls, value):
        from zoneinfo import ZoneInfo, ZoneInfoNotFoundError

        try:
            ZoneInfo(value)
        except (ZoneInfoNotFoundError, ValueError) as exc:
            raise ValueError("timezone must be a valid IANA timezone") from exc
        return value

    @field_validator("updated_at")
    @classmethod
    def utc_updated_at(cls, value):
        if value.tzinfo is None or value.utcoffset() is None:
            raise ValueError("preference timestamp must be timezone-aware")
        return value.astimezone(timezone.utc)


class SummaryAcademicItem(SummarySchema):
    source_id: str = Field(min_length=1, max_length=64)
    kind: Literal["task", "assignment", "exam"]
    title: str = Field(min_length=1, max_length=200)
    subject: str | None = Field(default=None, max_length=120)
    due_date: date
    due_time: time | None = None
    status: str = Field(min_length=1, max_length=40)


class BriefingSession(SummarySchema):
    session_id: str = Field(min_length=1, max_length=64)
    title: str = Field(min_length=1, max_length=200)
    subject: str = Field(min_length=1, max_length=120)
    starts_at: datetime
    planned_minutes: int = Field(ge=1, le=1440)
    state: Literal["pending", "in_progress", "completed", "skipped"]

    @field_validator("starts_at")
    @classmethod
    def utc_start(cls, value):
        if value.tzinfo is None or value.utcoffset() is None:
            raise ValueError("session timestamps must be timezone-aware")
        return value.astimezone(timezone.utc)


class AcademicPriority(SummarySchema):
    source_id: str = Field(min_length=1, max_length=64)
    title: str = Field(min_length=1, max_length=200)
    subject: str | None = Field(default=None, max_length=120)
    score: float = Field(ge=0, le=100)
    explanation: str = Field(min_length=1, max_length=400)


class DailyAcademicBriefing(SummarySchema):
    student_id: str = Field(min_length=1, max_length=64)
    local_date: date
    timezone: str = Field(min_length=1, max_length=80)
    generated_at: datetime
    confirmed_daily_plan_exists: bool
    due_today: list[SummaryAcademicItem] = Field(default_factory=list, max_length=200)
    approaching_deadlines: list[SummaryAcademicItem] = Field(default_factory=list, max_length=200)
    overdue_work: list[SummaryAcademicItem] = Field(default_factory=list, max_length=200)
    upcoming_exams: list[SummaryAcademicItem] = Field(default_factory=list, max_length=100)
    sessions_today: list[BriefingSession] = Field(default_factory=list, max_length=300)
    proposed_sessions: list[PlannedSession] = Field(default_factory=list, max_length=100)
    priorities: list[AcademicPriority] = Field(default_factory=list, max_length=10)
    recommendations: list[AcademicRecommendation] = Field(default_factory=list, max_length=10)
    content: str = Field(min_length=1, max_length=3500)
    source_digest: str = Field(min_length=64, max_length=64)

    @field_validator("generated_at")
    @classmethod
    def utc_generated_at(cls, value):
        if value.tzinfo is None or value.utcoffset() is None:
            raise ValueError("generation timestamp must be timezone-aware")
        return value.astimezone(timezone.utc)


class SubjectStudyDuration(SummarySchema):
    subject: str = Field(min_length=1, max_length=120)
    planned_minutes: int = Field(ge=0)
    actual_logged_minutes: int | None = Field(default=None, ge=0)


class WeeklyAcademicSummary(SummarySchema):
    student_id: str = Field(min_length=1, max_length=64)
    period_start: date
    period_end: date
    timezone: str = Field(min_length=1, max_length=80)
    generated_at: datetime
    tasks_completed_during_period: int = Field(ge=0)
    assignments_completed_during_period: int = Field(ge=0)
    pending_tasks_now: int = Field(ge=0)
    overdue_tasks_now: int = Field(ge=0)
    pending_assignments_now: int = Field(ge=0)
    overdue_assignments_now: int = Field(ge=0)
    planned_study_minutes: int = Field(ge=0)
    actual_logged_study_minutes: int | None = Field(default=None, ge=0)
    completed_sessions_scheduled_in_period: int = Field(ge=0)
    skipped_sessions_scheduled_in_period: int = Field(ge=0)
    sessions_missing_completion_timestamp: int = Field(ge=0)
    sessions_missing_actual_duration: int = Field(ge=0)
    subject_durations: list[SubjectStudyDuration] = Field(default_factory=list, max_length=100)
    completion_rate_numerator: int = Field(ge=0)
    completion_rate_denominator: int = Field(ge=0)
    completion_rate_percent: float | None = Field(default=None, ge=0, le=100)
    completion_rate_data_complete: bool = True
    upcoming_deadlines: list[SummaryAcademicItem] = Field(default_factory=list, max_length=200)
    upcoming_exams: list[SummaryAcademicItem] = Field(default_factory=list, max_length=100)
    priorities: list[AcademicPriority] = Field(default_factory=list, max_length=10)
    recommendations: list[AcademicRecommendation] = Field(default_factory=list, max_length=10)
    content: str = Field(min_length=1, max_length=3500)
    source_digest: str = Field(min_length=64, max_length=64)

    @model_validator(mode="after")
    def valid_period_and_rate(self):
        if self.period_end < self.period_start:
            raise ValueError("summary period end must not precede its start")
        if self.completion_rate_denominator == 0 and self.completion_rate_percent is not None:
            raise ValueError("completion rate must be unknown when the denominator is zero")
        if self.completion_rate_denominator and self.completion_rate_data_complete and self.completion_rate_percent is None:
            raise ValueError("completion rate is required when its denominator is nonzero")
        if self.completion_rate_numerator > self.completion_rate_denominator:
            raise ValueError("completion numerator cannot exceed denominator")
        return self

    @field_validator("generated_at")
    @classmethod
    def utc_generated_at(cls, value):
        if value.tzinfo is None or value.utcoffset() is None:
            raise ValueError("generation timestamp must be timezone-aware")
        return value.astimezone(timezone.utc)


class AcademicSummaryRecord(SummarySchema):
    database_id: str | None = Field(default=None, alias="_id", exclude=True)
    summary_id: str = Field(min_length=1, max_length=64)
    student_id: str = Field(min_length=1, max_length=64)
    summary_type: Literal["daily_briefing", "weekly_summary"]
    period_start: date
    period_end: date
    status: Literal["generated", "queued", "suppressed", "accepted", "delivered", "failed", "expired"] = "generated"
    source_digest: str = Field(min_length=64, max_length=64)
    content: str = Field(min_length=1, max_length=3500)
    snapshot: dict[str, object] = Field(max_length=50)
    suppression_reason: str | None = Field(default=None, max_length=64)
    created_at: datetime
    updated_at: datetime

    @field_validator("student_id", mode="before")
    @classmethod
    def owner_id_to_string(cls, value):
        return str(value) if isinstance(value, ObjectId) else value

    @field_validator("database_id", mode="before")
    @classmethod
    def mongo_id_to_string(cls, value):
        return str(value) if isinstance(value, ObjectId) else value

    @field_validator("created_at", "updated_at")
    @classmethod
    def utc_timestamps(cls, value):
        if value.tzinfo is None or value.utcoffset() is None:
            raise ValueError("summary timestamps must be timezone-aware")
        return value.astimezone(timezone.utc)
