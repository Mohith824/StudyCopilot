"""Deterministic adaptive scheduling and recommendation contracts."""

from datetime import datetime, timezone
from typing import Literal
from pydantic import BaseModel, ConfigDict, Field, field_validator, model_validator


class AdaptiveSchema(BaseModel):
    model_config = ConfigDict(extra="forbid", str_strip_whitespace=True)


class AdaptiveAdjustment(AdaptiveSchema):
    kind: Literal["session_duration", "workload_estimate", "subject_allocation", "daily_target", "task_priority"]
    label: str = Field(min_length=1, max_length=120)
    factor: float = Field(ge=0.8, le=1.2)
    sample_count: int = Field(ge=1)
    explanation: str = Field(min_length=1, max_length=300)


class RecommendationEvidence(AdaptiveSchema):
    source_type: Literal["academic_record", "study_session", "progress_metric", "student_memory"]
    reference: str = Field(min_length=1, max_length=100)
    detail: str = Field(min_length=1, max_length=240)


class AcademicRecommendation(AdaptiveSchema):
    recommendation_id: str = Field(min_length=1, max_length=64)
    recommendation_type: Literal[
        "urgent_assignment", "urgent_exam", "study_consistency", "realistic_workload",
        "difficult_subject", "unfinished_session", "upcoming_commitment",
    ]
    suggested_action: str = Field(min_length=1, max_length=240)
    explanation: str = Field(min_length=1, max_length=400)
    evidence: list[RecommendationEvidence] = Field(min_length=1, max_length=8)
    academic_record_references: list[str] = Field(default_factory=list, max_length=20)
    generated_at: datetime
    urgency_score: float = Field(ge=0, le=100)
    relevance_score: float = Field(ge=0, le=100)
    evidence_score: float = Field(ge=0, le=100)
    feedback_action: Literal["accepted", "dismissed", "corrected"] | None = None

    @field_validator("generated_at")
    @classmethod
    def utc_timestamp(cls, value):
        if value.tzinfo is None or value.utcoffset() is None:
            raise ValueError("recommendation timestamp must be timezone-aware")
        return value.astimezone(timezone.utc)

    @property
    def rank_score(self) -> float:
        return round(.5 * self.urgency_score + .3 * self.relevance_score + .2 * self.evidence_score, 2)


class RecommendationFeedback(AdaptiveSchema):
    student_id: str = Field(min_length=1, max_length=64)
    recommendation_id: str = Field(min_length=1, max_length=64)
    action: Literal["accepted", "dismissed", "corrected"]
    correction: str | None = Field(default=None, min_length=1, max_length=400)
    state_version: int = Field(ge=0)
    updated_at: datetime

    @field_validator("updated_at")
    @classmethod
    def timestamp_is_aware(cls, value):
        if value.tzinfo is None or value.utcoffset() is None:
            raise ValueError("feedback timestamp must be timezone-aware")
        return value.astimezone(timezone.utc)

    @model_validator(mode="after")
    def correction_required(self):
        if self.action == "corrected" and not self.correction:
            raise ValueError("corrected feedback requires a correction")
        if self.action != "corrected" and self.correction is not None:
            raise ValueError("correction is only allowed for corrected feedback")
        return self


class RecommendationFeedbackInput(AdaptiveSchema):
    recommendation_id: str = Field(min_length=1, max_length=64)
    action: Literal["accepted", "dismissed", "corrected"]
    correction: str | None = Field(default=None, min_length=1, max_length=400)
    expected_version: int | None = Field(default=None, ge=0)

    @model_validator(mode="after")
    def correction_required(self):
        if self.action == "corrected" and not self.correction:
            raise ValueError("corrected feedback requires a correction")
        if self.action != "corrected" and self.correction is not None:
            raise ValueError("correction is only allowed for corrected feedback")
        return self
