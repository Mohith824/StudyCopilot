"""Internal, validated context and response contracts for AI orchestration."""

from datetime import date, datetime, time, timezone
from typing import Literal

from pydantic import BaseModel, ConfigDict, Field, field_validator, model_validator
from zoneinfo import ZoneInfo, ZoneInfoNotFoundError
from app.schemas.adaptive_learning import AdaptiveAdjustment, AcademicRecommendation


class AgentSchema(BaseModel):
    model_config = ConfigDict(extra="forbid", strict=True)


class TaskCreateArgs(AgentSchema):
    title: str = Field(min_length=1, max_length=200)
    description: str | None = Field(default=None, max_length=2000)
    subject: str | None = Field(default=None, max_length=120)
    due_date: date | None = None
    due_time: time | None = None
    estimated_study_minutes: int | None = Field(default=None, ge=1, le=1440)
    priority: Literal["low", "medium", "high"] = "medium"


class TaskListArgs(AgentSchema):
    status: Literal["all", "open", "pending", "in_progress", "completed"] = "open"
    subject: str | None = Field(default=None, max_length=120)
    due_from: date | None = None
    due_to: date | None = None
    time_filter: Literal["all", "upcoming", "overdue"] = "all"


class TaskUpdateArgs(AgentSchema):
    reference: str = Field(min_length=1, max_length=200)
    title: str | None = Field(default=None, min_length=1, max_length=200)
    description: str | None = Field(default=None, max_length=2000)
    subject: str | None = Field(default=None, max_length=120)
    due_date: date | None = None
    due_time: time | None = None
    estimated_study_minutes: int | None = Field(default=None, ge=1, le=1440)
    priority: Literal["low", "medium", "high"] | None = None
    status: Literal["pending", "in_progress"] | None = None

    @model_validator(mode="after")
    def has_update(self):
        if all(getattr(self, field) is None for field in (
            "title", "description", "subject", "due_date", "due_time",
            "estimated_study_minutes", "priority", "status",
        )):
            raise ValueError("at least one task update field is required")
        return self


class RecordReferenceArgs(AgentSchema):
    reference: str = Field(min_length=1, max_length=200)


class AssignmentCreateArgs(AgentSchema):
    title: str = Field(min_length=1, max_length=200)
    subject: str = Field(min_length=1, max_length=120)
    description: str | None = Field(default=None, max_length=2000)
    due_date: date | None = None
    due_time: time | None = None
    estimated_study_minutes: int | None = Field(default=None, ge=1, le=1440)
    priority: Literal["low", "medium", "high"] = "medium"


class AssignmentUpdateArgs(TaskUpdateArgs):
    """Assignment fields use the same validated edit shape as general tasks."""


class AssignmentListArgs(AgentSchema):
    status: Literal["all", "open", "pending", "in_progress", "completed"] = "open"
    subject: str | None = Field(default=None, max_length=120)
    due_from: date | None = None
    due_to: date | None = None
    time_filter: Literal["all", "upcoming", "overdue"] = "all"


class ExamCreateArgs(AgentSchema):
    name: str = Field(min_length=1, max_length=200)
    subject: str = Field(min_length=1, max_length=120)
    exam_date: date
    exam_time: time | None = None
    syllabus_topics: list[str] = Field(default_factory=list, max_length=100)
    estimated_preparation_minutes: int | None = Field(default=None, ge=1, le=100_000)
    preparation_status: Literal["not_started", "in_progress", "ready"] = "not_started"

    @field_validator("exam_time")
    @classmethod
    def student_local_exam_time(cls, value: time | None) -> time | None:
        return value.replace(tzinfo=None) if value is not None else None


class ExamUpdateArgs(AgentSchema):
    reference: str = Field(min_length=1, max_length=200)
    subject: str | None = Field(default=None, min_length=1, max_length=120)
    name: str | None = Field(default=None, min_length=1, max_length=200)
    exam_date: date | None = None
    exam_time: time | None = None
    syllabus_topics: list[str] | None = Field(default=None, max_length=100)
    estimated_preparation_minutes: int | None = Field(default=None, ge=1, le=100_000)
    preparation_status: Literal["not_started", "in_progress", "ready"] | None = None

    @field_validator("exam_time")
    @classmethod
    def student_local_exam_time(cls, value: time | None) -> time | None:
        return value.replace(tzinfo=None) if value is not None else None

    @model_validator(mode="after")
    def has_update(self):
        if all(getattr(self, field) is None for field in (
            "subject", "name", "exam_date", "exam_time", "syllabus_topics",
            "estimated_preparation_minutes", "preparation_status",
        )):
            raise ValueError("at least one exam update field is required")
        return self


class ExamListArgs(AgentSchema):
    period: Literal["all", "upcoming", "past"] = "upcoming"
    subject: str | None = Field(default=None, max_length=120)
    from_date: date | None = None
    to_date: date | None = None

    @model_validator(mode="after")
    def date_order(self):
        if self.from_date and self.to_date and self.from_date > self.to_date:
            raise ValueError("from_date must not be after to_date")
        return self


class StudyPlanGenerateArgs(AgentSchema):
    available_minutes: int = Field(ge=1, le=1440)
    study_date: date
    subjects: list[str] = Field(max_length=30)
    preferences: dict[str, str] = Field(default_factory=dict, max_length=20)
    period: Literal["daily", "weekly"] = "daily"
    priority_overrides: dict[str, Literal["low", "medium", "high"]] = Field(default_factory=dict, max_length=100)


class StudyPlanRescheduleArgs(AgentSchema):
    study_date: date
    available_minutes: int = Field(ge=1, le=1440)
    period: Literal["daily", "weekly"] = "daily"
    priority_overrides: dict[str, Literal["low", "medium", "high"]] = Field(default_factory=dict, max_length=100)


class ReminderSetArgs(AgentSchema):
    reference: str = Field(min_length=1, max_length=200)
    reminder_at: datetime

    @field_validator("reminder_at")
    @classmethod
    def aware_datetime(cls, value: datetime) -> datetime:
        if value.tzinfo is None or value.utcoffset() is None:
            raise ValueError("reminder_at must include a timezone")
        return value.astimezone(timezone.utc)


class ReminderListArgs(AgentSchema):
    status: Literal["all", "upcoming", "completed"] = "upcoming"


class ProgressArgs(AgentSchema):
    period: Literal["daily", "weekly", "monthly"] = "weekly"


class PreferencesUpdateArgs(AgentSchema):
    preference: Literal["study_start", "study_end", "language", "daily_study_minutes"]
    value: str = Field(min_length=1, max_length=100)

    @model_validator(mode="after")
    def validate_preference_value(self):
        if self.preference == "daily_study_minutes":
            try:
                minutes = int(self.value)
            except ValueError:
                raise ValueError("daily_study_minutes must be an integer") from None
            if not 1 <= minutes <= 1440:
                raise ValueError("daily_study_minutes must be between 1 and 1440")
        elif self.preference in {"study_start", "study_end"}:
            try:
                time.fromisoformat(self.value)
            except ValueError:
                raise ValueError("study preference time must be valid ISO time") from None
        return self


class ToolOutput(AgentSchema):
    status: Literal["success", "unavailable", "denied", "failed"]
    message: str = Field(min_length=1, max_length=400)


class AcademicRecord(AgentSchema):
    reference: str = Field(min_length=1, max_length=200)
    title: str = Field(min_length=1, max_length=200)
    description: str | None = Field(default=None, max_length=2000)
    subject: str | None = Field(default=None, max_length=120)
    due_date: date | None = None
    due_time: time | None = None
    estimated_study_minutes: int | None = None
    priority: Literal["low", "medium", "high"] = "medium"
    status: str | None = Field(default=None, max_length=40)
    created_at: datetime | None = None
    updated_at: datetime | None = None
    completed_at: datetime | None = None


class TaskToolOutput(ToolOutput):
    item: AcademicRecord | None = None
    items: list[AcademicRecord] = Field(default_factory=list, max_length=100)


class AssignmentToolOutput(ToolOutput):
    item: AcademicRecord | None = None
    items: list[AcademicRecord] = Field(default_factory=list, max_length=100)


class ExamRecord(AgentSchema):
    reference: str = Field(min_length=1, max_length=200)
    name: str = Field(min_length=1, max_length=200)
    subject: str = Field(min_length=1, max_length=120)
    exam_date: date
    exam_time: time | None = None
    timezone: str = "Asia/Kolkata"
    syllabus_topics: list[str] = Field(default_factory=list, max_length=100)
    estimated_preparation_minutes: int | None = None
    preparation_status: Literal["not_started", "in_progress", "ready"] = "not_started"
    days_remaining: int = 0


class ExamToolOutput(ToolOutput):
    item: ExamRecord | None = None
    items: list[ExamRecord] = Field(default_factory=list, max_length=100)


class StudySession(AgentSchema):
    subject: str | None = Field(default=None, max_length=120)
    activity: str = Field(min_length=1, max_length=200)
    starts_at: datetime
    duration_minutes: int = Field(ge=1, le=1440)
    duration_is_estimated: bool = True

    @field_validator("starts_at")
    @classmethod
    def aware_start(cls, value: datetime) -> datetime:
        if value.tzinfo is None or value.utcoffset() is None:
            raise ValueError("study session timestamp must include a timezone")
        return value.astimezone(timezone.utc)


class StudyPlanToolOutput(ToolOutput):
    sessions: list[StudySession] = Field(default_factory=list, max_length=300)
    plan_id: str | None = None
    plan_version: int | None = None
    period: Literal["daily", "weekly"] | None = None
    timezone: str = "UTC"
    unscheduled: list[dict[str, object]] = Field(default_factory=list, max_length=300)
    preview: bool = False
    adaptive_mode: Literal["baseline", "adapted"] = "baseline"
    adaptive_adjustments: list[AdaptiveAdjustment] = Field(default_factory=list, max_length=100)
    recommendations: list[AcademicRecommendation] = Field(default_factory=list, max_length=10)


class StudySessionListArgs(AgentSchema):
    from_date: date | None = None
    to_date: date | None = None

    @model_validator(mode="after")
    def date_order(self):
        if self.from_date and self.to_date and self.from_date > self.to_date:
            raise ValueError("from_date must not be after to_date")
        return self


class StudySessionUpdateArgs(AgentSchema):
    period: Literal["daily", "weekly"]
    start_date: date
    plan_version: int = Field(ge=1)
    state_version: int = Field(ge=0)
    session_id: str = Field(min_length=1, max_length=64)
    new_state: Literal["completed", "skipped"]
    actual_completed_minutes: int | None = Field(default=None, ge=0, le=1440)

    @model_validator(mode="after")
    def actual_duration_only_for_completion(self):
        if self.actual_completed_minutes is not None and self.new_state != "completed":
            raise ValueError("actual study duration is only valid when completing a session")
        return self


class StudySessionItem(AgentSchema):
    period: Literal["daily", "weekly"]
    start_date: date
    plan_version: int = Field(ge=1)
    state_version: int = Field(ge=0)
    session_id: str = Field(min_length=1, max_length=64)
    activity: str = Field(min_length=1, max_length=200)
    subject: str | None = Field(default=None, max_length=120)
    starts_at: datetime
    planned_duration_minutes: int = Field(ge=1, le=1440)
    state: Literal["pending", "in_progress", "completed", "skipped"]
    actual_completed_minutes: int | None = Field(default=None, ge=0, le=1440)
    duration_is_estimated: bool = True

    @field_validator("starts_at")
    @classmethod
    def aware_session_start(cls, value: datetime) -> datetime:
        if value.tzinfo is None or value.utcoffset() is None:
            raise ValueError("study session timestamp must include a timezone")
        return value.astimezone(timezone.utc)


class StudySessionListOutput(ToolOutput):
    timezone: str = "UTC"
    sessions: list[StudySessionItem] = Field(default_factory=list, max_length=500)


class StudySessionUpdateOutput(ToolOutput):
    timezone: str = "UTC"
    session: StudySessionItem | None = None


class ReminderRecord(AgentSchema):
    reference: str = Field(min_length=1, max_length=200)
    title: str = Field(min_length=1, max_length=200)
    remind_at: datetime
    status: Literal["upcoming", "completed", "cancelled"]

    @field_validator("remind_at")
    @classmethod
    def aware_reminder(cls, value: datetime) -> datetime:
        if value.tzinfo is None or value.utcoffset() is None:
            raise ValueError("reminder timestamp must include a timezone")
        return value.astimezone(timezone.utc)


class ReminderToolOutput(ToolOutput):
    item: ReminderRecord | None = None
    items: list[ReminderRecord] = Field(default_factory=list, max_length=100)


class ProgressSummary(AgentSchema):
    period: Literal["daily", "weekly", "monthly"] = "weekly"
    period_start: date | None = None
    period_end: date | None = None
    timezone: str = "UTC"
    completed_tasks: int = Field(default=0, ge=0)
    completed_assignments: int = Field(default=0, ge=0)
    pending_tasks: int = Field(default=0, ge=0)
    pending_assignments: int = Field(default=0, ge=0)
    overdue_tasks: int = Field(default=0, ge=0)
    overdue_assignments: int = Field(default=0, ge=0)
    completion_rate_numerator: int = Field(default=0, ge=0)
    completion_rate_denominator: int = Field(default=0, ge=0)
    completion_rate_percent: float | None = None
    planned_study_minutes: int = Field(default=0, ge=0)
    actual_logged_study_minutes: int | None = None
    completed_sessions: int = Field(default=0, ge=0)
    skipped_sessions: int = Field(default=0, ge=0)
    consistency_active_days: int = Field(default=0, ge=0)
    consistency_days_in_period: int = Field(default=0, ge=0)
    current_streak_days: int = Field(default=0, ge=0)
    longest_streak_days: int = Field(default=0, ge=0)
    consistency_percent: float | None = Field(default=None, ge=0, le=100)
    subject_durations: list[dict[str, object]] = Field(default_factory=list, max_length=100)
    duration_comparisons: list[dict[str, object]] = Field(default_factory=list, max_length=100)
    data_limitations: list[str] = Field(default_factory=list, max_length=20)
    recommendations: list[AcademicRecommendation] = Field(default_factory=list, max_length=10)


class ProgressToolOutput(ToolOutput):
    progress: ProgressSummary | None = None


class StudyPreferences(AgentSchema):
    study_start: str | None = None
    study_end: str | None = None
    language: str | None = None
    daily_study_minutes: int | None = Field(default=None, ge=1, le=1440)


class PreferencesToolOutput(ToolOutput):
    preferences: StudyPreferences | None = None


class AcademicContextRecord(AgentSchema):
    """A minimal authorized context record; reference is a safe display label, never an ID."""

    reference: str = Field(min_length=1, max_length=200)
    title: str = Field(min_length=1, max_length=200)
    subject: str | None = Field(default=None, max_length=120)
    due_date: date | None = None
    status: str | None = Field(default=None, max_length=40)
    source_record_id: str | None = Field(default=None, max_length=64)
    record_type: Literal["task", "assignment", "exam"] | None = None
    estimated_minutes: int | None = Field(default=None, ge=1, le=100_000)
    priority: Literal["low", "medium", "high"] = "medium"


class StudentAgentContext(AgentSchema):
    """Only data a verified identity is permitted to use for this request."""

    student_id: str = Field(min_length=1)
    subjects: list[str] = Field(default_factory=list, max_length=30)
    department: str | None = Field(default=None, max_length=100)
    semester: int | None = Field(default=None, ge=1, le=12)
    timezone: str = "Asia/Kolkata"
    study_preferences: StudyPreferences = Field(default_factory=StudyPreferences)
    relevant_academic_information: list[str] = Field(default_factory=list, max_length=30)
    tasks: list[AcademicContextRecord] = Field(default_factory=list, max_length=100)
    assignments: list[AcademicContextRecord] = Field(default_factory=list, max_length=100)
    exams: list[AcademicContextRecord] = Field(default_factory=list, max_length=100)
    study_sessions: list[AcademicContextRecord] = Field(default_factory=list, max_length=100)

    @field_validator("timezone")
    @classmethod
    def valid_timezone(cls, value: str) -> str:
        try:
            ZoneInfo(value)
        except (ZoneInfoNotFoundError, ValueError):
            raise ValueError("timezone must be a valid IANA timezone") from None
        return value


class AgentIdentityContext(AgentSchema):
    """Internal identity assertion supplied by an authenticated caller."""

    scope_key: str = Field(min_length=1, max_length=200)
    verified: bool = False
    student_id: str | None = None

    @model_validator(mode="after")
    def verified_requires_student(self):
        if self.verified and not self.student_id:
            raise ValueError("verified identity requires a student ID")
        return self


class AgentTurn(AgentSchema):
    intent: str = Field(max_length=60)
    outcome: str = Field(max_length=60)
    message: str = Field(max_length=400)
    user_message: str | None = Field(default=None, max_length=500)
    created_at: datetime

    @field_validator("created_at")
    @classmethod
    def aware_turn_time(cls, value: datetime) -> datetime:
        if value.tzinfo is None or value.utcoffset() is None:
            raise ValueError("agent turn timestamp must include a timezone")
        return value.astimezone(timezone.utc)


class PendingAgentOperation(AgentSchema):
    tool_name: str = Field(min_length=1, max_length=80)
    arguments: dict[str, object] = Field(max_length=30)
    missing_fields: list[str] = Field(default_factory=list, max_length=12)
    student_id: str | None = None
    confirmation_id: str | None = None
    operation_id: str | None = None
    preview_payload: dict[str, object] | None = Field(default=None, max_length=40)
    expires_at: datetime

    @field_validator("expires_at")
    @classmethod
    def aware_expiration(cls, value: datetime) -> datetime:
        if value.tzinfo is None or value.utcoffset() is None:
            raise ValueError("pending operation expiration must include a timezone")
        return value.astimezone(timezone.utc)


class PendingStudentMemory(AgentSchema):
    """A structured, confirmed-later preference request; no raw utterance is kept."""

    student_id: str = Field(min_length=1, max_length=64)
    kind: Literal["preferred_study_duration", "subject_preference", "difficult_subject"]
    value: str = Field(min_length=1, max_length=500)
    subject: str | None = Field(default=None, max_length=120)
    duration_minutes: int | None = Field(default=None, ge=20, le=90)
    source_reference: str = Field(min_length=1, max_length=160)
    expires_at: datetime

    @model_validator(mode="after")
    def valid_memory_shape(self):
        if self.kind == "preferred_study_duration" and self.duration_minutes is None:
            raise ValueError("a study duration preference requires duration_minutes")
        if self.kind != "preferred_study_duration" and self.duration_minutes is not None:
            raise ValueError("duration_minutes is only valid for a study duration preference")
        if self.kind in {"subject_preference", "difficult_subject"} and not self.subject:
            raise ValueError("a subject preference requires an authorized subject")
        if self.kind == "preferred_study_duration" and self.subject is not None:
            raise ValueError("a study duration preference cannot include a subject")
        return self

    @field_validator("expires_at")
    @classmethod
    def aware_memory_expiration(cls, value: datetime) -> datetime:
        if value.tzinfo is None or value.utcoffset() is None:
            raise ValueError("pending memory expiration must include a timezone")
        return value.astimezone(timezone.utc)


class PendingStudyPlanOffer(AgentSchema):
    """Short-lived, student-scoped permission to prepare a plan preview."""

    student_id: str = Field(min_length=1, max_length=64)
    available_minutes: int | None = Field(default=None, ge=1, le=1440)
    study_date: date
    period: Literal["daily", "weekly"] = "daily"
    expires_at: datetime

    @field_validator("expires_at")
    @classmethod
    def aware_expiration(cls, value: datetime) -> datetime:
        if value.tzinfo is None or value.utcoffset() is None:
            raise ValueError("plan offer expiration must include a timezone")
        return value.astimezone(timezone.utc)


class AgentConversationMemory(AgentSchema):
    """Bounded, student-scoped turn and pending-operation state."""

    student_id: str | None = None
    turns: list[AgentTurn] = Field(default_factory=list, max_length=6)
    pending_operation: PendingAgentOperation | None = None
    pending_memory_request: PendingStudentMemory | None = None
    pending_plan_offer: PendingStudyPlanOffer | None = None
    last_referenced_task: str | None = None
    last_recommendation_ids: list[str] = Field(default_factory=list, max_length=5)
    # Bounded per-incoming-message receipts let a worker retry retrieve the
    # already-generated response instead of advancing an action twice.
    processed_messages: list[dict[str, object]] = Field(default_factory=list, max_length=12)
    updated_at: datetime
    state_version: int = Field(default=0, ge=0)

    @field_validator("updated_at")
    @classmethod
    def aware_update_time(cls, value: datetime) -> datetime:
        if value.tzinfo is None or value.utcoffset() is None:
            raise ValueError("agent memory timestamp must include a timezone")
        return value.astimezone(timezone.utc)


class AgentResponse(AgentSchema):
    status: Literal[
        "deterministic", "classified", "clarification", "confirmation_required",
        "tool_result", "unauthorized", "unavailable", "error",
    ]
    intent: str | None = None
    tool_name: str | None = None
    message: str = Field(min_length=1, max_length=4096)
    action_ready: bool = False
    clarification_needed: bool = False
    missing_information: list[str] = Field(default_factory=list, max_length=12)
    context_required_information: list[str] = Field(default_factory=list, max_length=12)
    confirmation_id: str | None = None
    confirmation_arguments: dict[str, object] | None = Field(default=None, max_length=30)
    result_data: dict[str, object] | None = Field(default=None, max_length=40)
    tool_status: Literal["success", "unavailable", "denied", "failed"] | None = None

