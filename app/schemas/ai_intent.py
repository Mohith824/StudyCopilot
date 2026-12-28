"""Validated academic intent and entity data; no executable action schema."""

from datetime import date, datetime, time, timezone
from enum import StrEnum
from typing import Literal
from zoneinfo import ZoneInfo, ZoneInfoNotFoundError

from pydantic import BaseModel, ConfigDict, Field, field_validator, model_validator
from typing import ClassVar


class AcademicIntent(StrEnum):
    GREETING = "greeting"
    HELP = "help"
    ACADEMIC_QUESTION = "academic_question"
    CREATE_TASK = "create_task"
    LIST_TASKS = "list_tasks"
    UPDATE_TASK = "update_task"
    COMPLETE_TASK = "complete_task"
    DELETE_TASK = "delete_task"
    ADD_ASSIGNMENT = "add_assignment"
    VIEW_ASSIGNMENTS = "view_assignments"
    UPDATE_ASSIGNMENT = "update_assignment"
    ADD_EXAM = "add_exam"
    VIEW_EXAMS = "view_exams"
    UPDATE_EXAM = "update_exam"
    DELETE_EXAM = "delete_exam"
    GENERATE_STUDY_PLAN = "generate_study_plan"
    RESCHEDULE_STUDY_PLAN = "reschedule_study_plan"
    SET_REMINDER = "set_reminder"
    VIEW_REMINDERS = "view_reminders"
    VIEW_PROGRESS = "view_progress"
    UPDATE_STUDY_PREFERENCES = "update_study_preferences"
    CLARIFICATION_REQUIRED = "clarification_required"
    OUT_OF_SCOPE = "out_of_scope"
    UNKNOWN = "unknown"


class AcademicEntities(BaseModel):
    model_config = ConfigDict(extra="forbid")

    subject: str | None = Field(default=None, max_length=120)
    task_title: str | None = Field(default=None, max_length=200)
    task_reference: str | None = Field(default=None, max_length=200)
    assignment_title: str | None = Field(default=None, max_length=200)
    assignment_reference: str | None = Field(default=None, max_length=200)
    exam_name: str | None = Field(default=None, max_length=200)
    exam_reference: str | None = Field(default=None, max_length=200)
    exam_title: str | None = Field(default=None, max_length=200)
    deadline_date: date | None = None
    deadline_time: time | None = None
    exam_date: date | None = None
    # None means no exam time was supplied; date-only exams are valid.
    exam_time: time | None = None
    exam_period: Literal["all", "upcoming", "past"] | None = None
    syllabus_topics: list[str] | None = Field(default=None, max_length=100)
    estimated_preparation_minutes: int | None = Field(default=None, ge=1, le=100_000)
    preparation_status: Literal["not_started", "in_progress", "ready"] | None = None
    duration_minutes: int | None = Field(default=None, ge=1, le=1440)
    priority: Literal["low", "medium", "high"] | None = None
    priority_overrides: dict[str, Literal["low", "medium", "high"]] = Field(default_factory=dict, max_length=100)
    record_status: Literal["all", "open", "pending", "in_progress", "completed"] | None = None
    available_study_minutes: int | None = Field(default=None, ge=1, le=1440)
    available_study_date: date | None = None
    study_date: date | None = None
    study_session_reference: str | None = Field(default=None, max_length=200)
    time_of_day: Literal["morning", "afternoon", "evening", "night"] | None = None
    preference_name: str | None = Field(default=None, max_length=120)
    preference_value: str | None = Field(default=None, max_length=200)
    reminder_date: date | None = None
    reminder_time: time | None = None
    reminder_at: datetime | None = None

    @field_validator("exam_time")
    @classmethod
    def exam_time_is_student_local(cls, value: time | None) -> time | None:
        # Exam dates carry the student's timezone separately. A provider's
        # trailing Z on a clock-only value is not a UTC instant.
        return value.replace(tzinfo=None) if value is not None else None
    student_timezone: str | None = Field(default=None, max_length=80)

    @field_validator(
        "subject", "task_title", "task_reference", "assignment_title", "exam_name",
        "study_session_reference", "student_timezone", "exam_reference", "exam_title", "assignment_reference",
        "preference_name", "preference_value",
    )
    @classmethod
    def trim_optional_text(cls, value: str | None) -> str | None:
        if value is None:
            return None
        value = value.strip()
        return value or None

    @field_validator("student_timezone")
    @classmethod
    def validate_timezone(cls, value: str | None) -> str | None:
        if value is not None:
            try:
                ZoneInfo(value)
            except (ZoneInfoNotFoundError, ValueError):
                raise ValueError("student_timezone must be a valid IANA timezone") from None
        return value

    @field_validator("reminder_at")
    @classmethod
    def require_aware_reminder(cls, value: datetime | None) -> datetime | None:
        if value is not None:
            if value.tzinfo is None or value.utcoffset() is None:
                raise ValueError("reminder_at must include a timezone")
            return value.astimezone(timezone.utc)
        return value


class AcademicIntentResult(BaseModel):
    """Classification only. It does not authorize or execute any operation."""

    model_config = ConfigDict(extra="forbid")
    gemini_excluded_fields: ClassVar[tuple[str, ...]] = (
        "classification_source", "deterministic_command", "fallback_message",
        "provider_error_category", "provider_http_status",
    )

    intent: AcademicIntent
    entities: AcademicEntities = Field(default_factory=AcademicEntities)
    missing_required_information: list[str] = Field(default_factory=list, max_length=12)
    context_required_information: list[str] = Field(default_factory=list, max_length=12)
    clarification_needed: bool = False
    clarification_question: str | None = Field(default=None, max_length=400)
    action_ready: bool = True
    # A model confidence value is an uncalibrated ranking hint, not a probability.
    confidence: float | None = Field(default=None, ge=0, le=1, description="Not a calibrated probability.")
    classification_source: Literal["ai", "deterministic", "offline_fallback", "registration_service"] = "ai"
    deterministic_command: Literal["REGISTER", "CONFIRM", "CANCEL", "RESTART", "HELP", "STOP", "START"] | None = None
    fallback_message: str | None = Field(default=None, max_length=400)
    provider_error_category: str | None = Field(default=None, exclude=True)
    provider_http_status: int | None = Field(default=None, exclude=True)

    @model_validator(mode="after")
    def clarification_requires_question(self):
        if self.intent == AcademicIntent.CLARIFICATION_REQUIRED:
            self.clarification_needed = True
        if self.clarification_needed and not self.clarification_question:
            self.clarification_question = "Could you clarify the subject, item, or date you mean?"
        if not self.clarification_needed:
            self.clarification_question = None
        if self.clarification_needed or self.missing_required_information or self.context_required_information:
            self.action_ready = False
        return self
