"""Progress analytics report contracts; these report recorded activity only."""

from datetime import date, datetime, timezone
from pydantic import BaseModel, ConfigDict, Field, field_validator
from typing import Literal
from app.schemas.adaptive_learning import AcademicRecommendation


class ProgressSchema(BaseModel):
    model_config = ConfigDict(extra="forbid")


class SubjectProgress(ProgressSchema):
    subject: str
    planned_minutes: int = Field(ge=0)
    actual_logged_minutes: int | None = Field(default=None, ge=0)


class DurationComparison(ProgressSchema):
    source_record_id: str
    title: str
    subject: str | None = None
    estimated_minutes: int
    actual_logged_minutes: int | None = None


class StudentProgressReport(ProgressSchema):
    period: Literal["daily", "weekly", "monthly"]
    period_start: date
    period_end: date
    timezone: str
    generated_at: datetime
    completed_tasks: int = Field(ge=0)
    completed_assignments: int = Field(ge=0)
    pending_tasks: int = Field(ge=0)
    pending_assignments: int = Field(ge=0)
    overdue_tasks: int = Field(ge=0)
    overdue_assignments: int = Field(ge=0)
    completion_rate_numerator: int = Field(ge=0)
    completion_rate_denominator: int = Field(ge=0)
    completion_rate_percent: float | None = Field(default=None, ge=0, le=100)
    completion_rate_data_complete: bool
    planned_study_minutes: int = Field(ge=0)
    actual_logged_study_minutes: int | None = Field(default=None, ge=0)
    completed_sessions: int = Field(ge=0)
    skipped_sessions: int = Field(ge=0)
    subject_durations: list[SubjectProgress] = Field(default_factory=list, max_length=100)
    consistency_active_days: int = Field(ge=0)
    consistency_days_in_period: int = Field(ge=0)
    consistency_percent: float | None = Field(default=None, ge=0, le=100)
    current_streak_days: int = Field(ge=0)
    longest_streak_days: int = Field(ge=0)
    duration_comparisons: list[DurationComparison] = Field(default_factory=list, max_length=100)
    data_limitations: list[str] = Field(default_factory=list, max_length=20)
    recommendations: list[AcademicRecommendation] = Field(default_factory=list, max_length=10)

    @field_validator("generated_at")
    @classmethod
    def utc_generated_at(cls, value):
        if value.tzinfo is None or value.utcoffset() is None:
            raise ValueError("generated_at must be timezone-aware")
        return value.astimezone(timezone.utc)
