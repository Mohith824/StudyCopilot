"""Validated public schemas for student profiles."""

import re
from datetime import datetime, time, timezone
from zoneinfo import ZoneInfo, ZoneInfoNotFoundError

from pydantic import BaseModel, ConfigDict, Field, field_validator, model_validator

MIN_SEMESTER = 1
MAX_SEMESTER = 12
PHONE_PATTERN = re.compile(r"^\+[1-9]\d{7,14}$")


class StudentPreferences(BaseModel):
    study_start: time = time(8, 0)
    study_end: time = time(20, 0)
    language: str = "en"
    daily_study_minutes: int | None = Field(default=None, ge=1, le=1440)

    @model_validator(mode="after")
    def check_interval(self):
        if self.study_start >= self.study_end:
            raise ValueError("study_start must be earlier than study_end")
        return self


class StudentFields(BaseModel):
    name: str = Field(min_length=1, max_length=100)
    phone_number: str
    department: str = Field(min_length=1, max_length=100)
    semester: int = Field(ge=MIN_SEMESTER, le=MAX_SEMESTER)
    subjects: list[str] = Field(default_factory=list)
    timezone: str = "Asia/Kolkata"
    preferences: StudentPreferences = Field(default_factory=StudentPreferences)

    @field_validator("name", "department", mode="before")
    @classmethod
    def strip_nonempty(cls, value):
        if isinstance(value, str):
            value = value.strip()
        if not value:
            raise ValueError("must not be empty")
        return value

    @field_validator("phone_number")
    @classmethod
    def valid_phone(cls, value: str) -> str:
        if not PHONE_PATTERN.fullmatch(value):
            raise ValueError("phone_number must use international format, for example +919876543210")
        return value

    @field_validator("timezone")
    @classmethod
    def valid_timezone(cls, value: str) -> str:
        try:
            ZoneInfo(value)
        except (ZoneInfoNotFoundError, ValueError) as exc:
            raise ValueError("timezone must be a valid IANA timezone") from exc
        return value


class StudentCreate(StudentFields):
    pass


class StudentUpdate(BaseModel):
    name: str | None = Field(default=None, min_length=1, max_length=100)
    phone_number: str | None = None
    department: str | None = Field(default=None, min_length=1, max_length=100)
    semester: int | None = Field(default=None, ge=MIN_SEMESTER, le=MAX_SEMESTER)
    subjects: list[str] | None = None
    timezone: str | None = None
    preferences: StudentPreferences | None = None

    @field_validator("phone_number")
    @classmethod
    def valid_phone(cls, value):
        if value is not None and not PHONE_PATTERN.fullmatch(value):
            raise ValueError("phone_number must use international format")
        return value

    @field_validator("timezone")
    @classmethod
    def valid_timezone(cls, value):
        if value is not None:
            try:
                ZoneInfo(value)
            except (ZoneInfoNotFoundError, ValueError) as exc:
                raise ValueError("timezone must be a valid IANA timezone") from exc
        return value


class StudentResponse(StudentFields):
    id: str
    created_at: datetime
    updated_at: datetime

    model_config = ConfigDict(from_attributes=True)

    @field_validator("created_at", "updated_at")
    @classmethod
    def require_utc_aware(cls, value):
        if value.tzinfo is None:
            raise ValueError("timestamps must be timezone-aware")
        return value.astimezone(timezone.utc)
