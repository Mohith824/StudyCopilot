"""Validated response shape for read-only academic explanations."""

from pydantic import BaseModel, ConfigDict, Field


class AcademicAnswer(BaseModel):
    model_config = ConfigDict(extra="forbid", str_strip_whitespace=True)

    answer: str = Field(min_length=1, max_length=2400)
