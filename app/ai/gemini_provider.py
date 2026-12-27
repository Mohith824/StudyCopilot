"""Async Gemini implementation of the provider-neutral AI contract."""

import asyncio
import json
from typing import Any, TypeVar

from pydantic import BaseModel, ValidationError

from app.ai.errors import (
    AIAuthenticationError,
    AIConfigurationError,
    AIError,
    AIIncompleteResponseError,
    AIInvalidResponseError,
    AIModelUnavailableError,
    AINetworkError,
    AIRateLimitError,
    AIRefusalError,
    AITransientError,
    AITimeoutError,
)
from app.ai.provider import GeneratedStructured, GeneratedText, TokenUsage
from app.config import Settings, settings

TModel = TypeVar("TModel", bound=BaseModel)


class GeminiAIProvider:
    """Use Google's official SDK asynchronously without leaking SDK errors."""

    provider_name = "gemini"

    def __init__(
        self,
        config: Settings = settings,
        *,
        client: Any | None = None,
        types_module: Any | None = None,
    ):
        self.config = config
        self.model = config.gemini_model
        self._client = client
        self._types = None

        if not config.ai_enabled:
            raise AIConfigurationError()
        if config.ai_provider.strip().lower() != "gemini":
            raise AIConfigurationError()
        if config.gemini_api_key is None or not config.gemini_api_key.get_secret_value().strip():
            raise AIConfigurationError()
        if config.ai_test_mode and (
            client is None or not getattr(client, "is_test_transport", False)
        ):
            raise AIConfigurationError()

        # Import and construct lazily. This performs no network I/O.
        try:
            if types_module is None:
                from google import genai
                from google.genai import types
            else:
                genai = None
                types = types_module
        except ImportError:
            raise AIConfigurationError() from None
        self._types = types
        if self._client is None:
            try:
                self._client = genai.Client(
                    api_key=config.gemini_api_key.get_secret_value(),
                    http_options=types.HttpOptions(
                        timeout=int(config.ai_request_timeout_seconds * 1000),
                        retry_options=types.HttpRetryOptions(attempts=1),
                    ),
                )
            except Exception:
                raise AIConfigurationError() from None

    async def generate_text(
        self,
        prompt: str,
        *,
        system_instruction: str | None = None,
        max_output_tokens: int | None = None,
    ) -> GeneratedText:
        response = await self._generate(
            prompt,
            system_instruction=system_instruction,
            max_output_tokens=max_output_tokens,
        )
        text = self._read_text(response)
        if not text.strip():
            raise AIIncompleteResponseError()
        return GeneratedText(text=text, provider=self.provider_name, model=self._model_name(response), usage=self._usage(response))

    async def generate_structured(
        self,
        prompt: str,
        *,
        schema: type[TModel],
        system_instruction: str | None = None,
        max_output_tokens: int | None = None,
    ) -> GeneratedStructured:
        response = await self._generate(
            prompt,
            system_instruction=system_instruction,
            max_output_tokens=max_output_tokens,
            response_schema=schema,
        )
        try:
            parsed = getattr(response, "parsed", None)
            if isinstance(parsed, schema):
                value = parsed
            elif parsed is not None:
                value = schema.model_validate(parsed)
            else:
                text = self._read_text(response)
                if not text.strip():
                    raise AIIncompleteResponseError()
                value = schema.model_validate_json(text)
        except AIError:
            raise
        except (ValidationError, ValueError, TypeError, json.JSONDecodeError):
            raise AIInvalidResponseError() from None
        except Exception:
            raise AIInvalidResponseError() from None
        return GeneratedStructured(value=value, provider=self.provider_name, model=self._model_name(response), usage=self._usage(response))

    async def _generate(
        self,
        prompt: str,
        *,
        system_instruction: str | None,
        max_output_tokens: int | None,
        response_schema: type[BaseModel] | None = None,
    ):
        if not isinstance(prompt, str) or not prompt.strip():
            raise AIInvalidResponseError()
        generation_config = self._types.GenerateContentConfig(
            system_instruction=system_instruction,
            max_output_tokens=max_output_tokens or self.config.ai_max_output_tokens,
            temperature=0,
            response_mime_type="application/json" if response_schema else None,
            response_json_schema=(
                self._response_json_schema(response_schema) if response_schema else None
            ),
        )
        attempt = 0
        while True:
            try:
                response = await asyncio.wait_for(
                    self._client.aio.models.generate_content(
                        model=self.model,
                        contents=prompt,
                        config=generation_config,
                    ),
                    timeout=self.config.ai_request_timeout_seconds,
                )
                self._check_finish_reason(response)
                return response
            except asyncio.TimeoutError:
                error: AIError = AITimeoutError()
            except AIError as exc:
                error = exc
            except Exception as exc:
                error = self._translate_exception(exc)

            if not self._is_retryable(error) or attempt >= self.config.ai_max_retries:
                raise error from None
            attempt += 1
            await asyncio.sleep(min(0.2 * (2 ** (attempt - 1)), 1.0))

    @staticmethod
    def _check_finish_reason(response: Any) -> None:
        candidates = getattr(response, "candidates", None) or []
        if not candidates:
            return
        reason = str(getattr(candidates[0], "finish_reason", "")).upper()
        if any(tag in reason for tag in ("SAFETY", "RECITATION", "BLOCKLIST", "PROHIBITED")):
            raise AIRefusalError()
        if any(tag in reason for tag in ("MAX_TOKENS", "MALFORMED_FUNCTION_CALL", "UNSPECIFIED")):
            raise AIIncompleteResponseError()

    @staticmethod
    def _read_text(response: Any) -> str:
        try:
            text = response.text
        except Exception:
            raise AIInvalidResponseError() from None
        if not isinstance(text, str):
            raise AIInvalidResponseError()
        return text

    def _translate_exception(self, exc: Exception) -> AIError:
        status = getattr(exc, "code", None) or getattr(exc, "status_code", None)
        try:
            status = int(status)
        except (TypeError, ValueError):
            status = None
        name = type(exc).__name__.lower()
        safe_classification_text = str(exc).lower()
        if "timeout" in name or isinstance(exc, TimeoutError):
            return AITimeoutError()
        if (
            status in (401, 403)
            or "unauthenticated" in name
            or "permissiondenied" in name
            or (status == 400 and "api key" in safe_classification_text)
        ):
            return AIAuthenticationError(status_code=status)
        if status == 404 or "notfound" in name:
            return AIModelUnavailableError(status_code=status)
        if status == 429 or "resourceexhausted" in name:
            return AIRateLimitError(status_code=status)
        if status is not None and status >= 500:
            return AITransientError(status_code=status)
        if isinstance(exc, (ConnectionError, OSError)):
            return AINetworkError()
        if any(word in name for word in ("connecterror", "networkerror", "transporterror", "requesterror")):
            return AINetworkError()
        return AIInvalidResponseError(status_code=status)

    @classmethod
    def _response_json_schema(cls, model: type[BaseModel]) -> dict[str, Any]:
        """Build a compact Gemini schema while leaving validation to the full model.

        Pydantic's domain schema contains optional-property unions, bounds,
        metadata and implementation-only fields. Gemini's constrained decoder
        can reject schemas with excessive branching. Optional fields are sent as
        required nullable values; the original Pydantic model still validates
        every value and constraint after generation.
        """
        schema = model.model_json_schema(mode="validation")
        definitions = schema.pop("$defs", {})
        excluded = set(getattr(model, "gemini_excluded_fields", ()))

        def compact(node: Any) -> Any:
            if isinstance(node, list):
                return [compact(item) for item in node]
            if not isinstance(node, dict):
                return node
            reference = node.get("$ref")
            if reference:
                target = definitions
                for part in reference.removeprefix("#/$defs/").split("/"):
                    target = target[part]
                merged = {key: value for key, value in node.items() if key != "$ref"}
                return compact({**target, **merged})

            result: dict[str, Any] = {}
            for key, value in node.items():
                if key in {"title", "description", "default", "examples", "deprecated", "readOnly", "writeOnly"}:
                    continue
                if key in {"maxLength", "minLength", "minimum", "maximum", "exclusiveMinimum", "exclusiveMaximum"}:
                    continue
                if key == "properties" and isinstance(value, dict):
                    props = {name: compact(prop) for name, prop in value.items() if name not in excluded}
                    result[key] = props
                    # Required nullable fields reduce decoder branching compared
                    # with many optional properties.
                    result["required"] = list(props)
                    continue
                if key == "anyOf":
                    branches = value
                    non_null = [branch for branch in branches if branch.get("type") != "null"]
                    nullable = len(non_null) != len(branches)
                    if len(non_null) == 1 and "type" in non_null[0]:
                        branch = compact(non_null[0])
                        branch_type = branch["type"]
                        branch["type"] = [branch_type, "null"] if nullable else branch_type
                        result.update(branch)
                    else:
                        result[key] = compact(branches)
                    continue
                if key == "required":
                    continue
                result[key] = compact(value)
            if "properties" in result:
                result["required"] = list(result["properties"])
            return result

        compacted = compact(schema)
        if "properties" in compacted:
            compacted["required"] = list(compacted["properties"])
        return compacted

    @staticmethod
    def _is_retryable(error: AIError) -> bool:
        return isinstance(error, (AIRateLimitError, AITimeoutError, AINetworkError, AITransientError))

    @staticmethod
    def _model_name(response: Any) -> str:
        try:
            value = getattr(response, "model_version", None)
        except Exception:
            value = None
        return value if isinstance(value, str) and value else "configured-model"

    @staticmethod
    def _usage(response: Any) -> TokenUsage | None:
        try:
            metadata = getattr(response, "usage_metadata", None)
            if metadata is None:
                return None
            input_tokens = getattr(metadata, "prompt_token_count", None)
            output_tokens = getattr(metadata, "candidates_token_count", None)
            total_tokens = getattr(metadata, "total_token_count", None)
            values = (input_tokens, output_tokens, total_tokens)
            if not any(value is not None for value in values):
                return None
            return TokenUsage(
                input_tokens=input_tokens,
                output_tokens=output_tokens,
                total_tokens=total_tokens,
            )
        except Exception:
            return None

    async def close(self) -> None:
        aio = getattr(self._client, "aio", None)
        close = getattr(aio, "aclose", None)
        if close is not None:
            await close()
