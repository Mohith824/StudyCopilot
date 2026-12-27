"""Vendor-neutral async provider contracts and response metadata."""

from dataclasses import dataclass
from typing import Protocol, TypeVar

from pydantic import BaseModel

TModel = TypeVar("TModel", bound=BaseModel)


@dataclass(frozen=True)
class TokenUsage:
    input_tokens: int | None = None
    output_tokens: int | None = None
    total_tokens: int | None = None


@dataclass(frozen=True)
class GeneratedText:
    text: str
    provider: str
    model: str
    usage: TokenUsage | None = None


@dataclass(frozen=True)
class GeneratedStructured:
    value: BaseModel
    provider: str
    model: str
    usage: TokenUsage | None = None


class AIProvider(Protocol):
    """The business layer depends on this interface, not on a vendor SDK."""

    provider_name: str

    async def generate_text(
        self,
        prompt: str,
        *,
        system_instruction: str | None = None,
        max_output_tokens: int | None = None,
    ) -> GeneratedText: ...

    async def generate_structured(
        self,
        prompt: str,
        *,
        schema: type[TModel],
        system_instruction: str | None = None,
        max_output_tokens: int | None = None,
    ) -> GeneratedStructured: ...
