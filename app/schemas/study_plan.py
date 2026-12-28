"""Validated persisted study plans and deterministic planner contracts."""

from datetime import date, datetime, timezone
from typing import Literal

from pydantic import BaseModel, ConfigDict, Field, field_validator
from app.schemas.adaptive_learning import AdaptiveAdjustment, AcademicRecommendation


class StudyPlanSchema(BaseModel):
    model_config = ConfigDict(extra="forbid", str_strip_whitespace=True)


class PlannedSession(StudyPlanSchema):
    session_id: str = Field(min_length=1, max_length=64)
    source_record_id: str = Field(min_length=1, max_length=64)
    source_type: Literal["task", "assignment", "exam"]
    source_title: str = Field(min_length=1, max_length=200)
    subject: str | None = Field(default=None, max_length=120)
    starts_at: datetime
    planned_duration_minutes: int = Field(ge=1, le=1440)
    state: Literal["pending", "in_progress", "completed", "skipped"] = "pending"
    actual_completed_minutes: int | None = Field(default=None, ge=0, le=1440)
    completed_at: datetime | None = None
    priority_score: float = Field(ge=0, le=100)
    priority_explanation: str = Field(min_length=1, max_length=400)
    duration_is_estimated: bool = True

    @field_validator("starts_at", "completed_at")
    @classmethod
    def utc_start(cls, value: datetime | None) -> datetime | None:
        if value is None:
            return None
        if value.tzinfo is None or value.utcoffset() is None:
            raise ValueError("session start must be timezone-aware")
        return value.astimezone(timezone.utc)


class UnscheduledWork(StudyPlanSchema):
    source_title: str = Field(min_length=1, max_length=200)
    subject: str | None = Field(default=None, max_length=120)
    remaining_minutes: int | None = Field(default=None, ge=0)
    reason: Literal["insufficient_available_time", "missing_duration_estimate", "outside_plan_window"]


class StudyPlanSnapshot(StudyPlanSchema):
    plan_id: str = Field(min_length=1, max_length=64)
    period: Literal["daily", "weekly"]
    start_date: date
    plan_version: int = Field(ge=1)
    generated_at: datetime
    timezone: str = Field(min_length=1, max_length=80)
    sessions: list[PlannedSession] = Field(max_length=300)
    unscheduled_work: list[UnscheduledWork] = Field(default_factory=list, max_length=300)
    academic_source_ids: list[str] = Field(default_factory=list, max_length=300)
    source_digest: str = Field(min_length=1, max_length=64)
    operation_id: str | None = Field(default=None, max_length=128)
    operation_digest: str | None = Field(default=None, max_length=64)
    adaptive_mode: Literal["baseline", "adapted"] = "baseline"
    adaptive_adjustments: list[AdaptiveAdjustment] = Field(default_factory=list, max_length=100)
    recommendations: list[AcademicRecommendation] = Field(default_factory=list, max_length=20)

    @field_validator("generated_at")
    @classmethod
    def utc_generated_at(cls, value: datetime) -> datetime:
        if value.tzinfo is None or value.utcoffset() is None:
            raise ValueError("generation timestamp must be timezone-aware")
        return value.astimezone(timezone.utc)


class StudyPlanDocument(StudyPlanSchema):
    student_id: str = Field(min_length=1)
    period: Literal["daily", "weekly"]
    start_date: date
    plan_id: str = Field(min_length=1, max_length=64)
    plan_version: int = Field(ge=1)
    state_version: int = Field(ge=0)
    current: StudyPlanSnapshot
    history: list[StudyPlanSnapshot] = Field(default_factory=list, max_length=100)
    applied_session_operations: list[str] = Field(default_factory=list, max_length=1000)


class StudyPlanPreview(StudyPlanSchema):
    """The preview is persisted verbatim after the matching confirmation."""
    plan: StudyPlanSnapshot
    expected_plan_version: int = Field(ge=0)
    expected_state_version: int = Field(ge=0)

