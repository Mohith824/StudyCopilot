"""Mocked Gemini SDK tests; no external AI calls are made."""

import asyncio
from types import SimpleNamespace

import pytest
from pydantic import BaseModel

from app.ai.errors import (
    AIAuthenticationError,
    AIConfigurationError,
    AIIncompleteResponseError,
    AIInvalidResponseError,
    AIModelUnavailableError,
    AINetworkError,
    AIRateLimitError,
    AIRefusalError,
    AITimeoutError,
)
from app.ai.gemini_provider import GeminiAIProvider
from app.config import Settings


class SimpleOutput(BaseModel):
    label: str


class FakeTypes:
    class GenerateContentConfig:
        def __init__(self, **kwargs):
            self.values = kwargs

    class HttpOptions:
        def __init__(self, **kwargs):
            self.values = kwargs

    class HttpRetryOptions:
        def __init__(self, **kwargs):
            self.values = kwargs


class FakeModels:
    def __init__(self, outcomes):
        self.outcomes = list(outcomes)
        self.calls = []

    async def generate_content(self, **kwargs):
        self.calls.append(kwargs)
        outcome = self.outcomes.pop(0)
        if isinstance(outcome, BaseException):
            raise outcome
        return outcome


class FakeClient:
    is_test_transport = True

    def __init__(self, *outcomes):
        self.models = FakeModels(outcomes)
        self.aio = SimpleNamespace(models=self.models)


class FakeAPIError(Exception):
    def __init__(self, code, message="private provider details"):
        super().__init__(message)
        self.code = code


def configured_settings(**overrides):
    values = {
        "_env_file": None,
        "ai_enabled": True,
        "ai_test_mode": True,
        "gemini_api_key": "synthetic-secret-key",
        "gemini_model": "gemini-test-flash",
        "ai_max_retries": 0,
    }
    values.update(overrides)
    return Settings(**values)


def response(*, text="ok", parsed=None, finish="STOP", usage=None):
    return SimpleNamespace(
        text=text,
        parsed=parsed,
        candidates=[SimpleNamespace(finish_reason=finish)],
        usage_metadata=usage,
        model_version="gemini-test-flash-actual",
    )


def provider(outcomes, config=None):
    client = FakeClient(*outcomes)
    return GeminiAIProvider(config or configured_settings(), client=client, types_module=FakeTypes), client


@pytest.mark.anyio
async def test_gemini_text_generation_is_async_and_returns_usage_metadata():
    usage = SimpleNamespace(prompt_token_count=8, candidates_token_count=3, total_token_count=11)
    instance, client = provider([response(text="safe result", usage=usage)])
    result = await instance.generate_text("synthetic prompt", system_instruction="classify")
    assert result.text == "safe result"
    assert result.provider == "gemini"
    assert result.model == "gemini-test-flash-actual"
    assert result.usage.input_tokens == 8
    assert result.usage.total_tokens == 11
    assert client.models.calls[0]["model"] == "gemini-test-flash"
    assert client.models.calls[0]["config"].values["max_output_tokens"] == 512


@pytest.mark.anyio
async def test_structured_generation_validates_pydantic_response():
    instance, _ = provider([response(parsed={"label": "academic"})])
    result = await instance.generate_structured("synthetic prompt", schema=SimpleOutput)
    assert result.value == SimpleOutput(label="academic")


@pytest.mark.anyio
async def test_current_official_sdk_builds_structured_config_without_network_request():
    from google.genai import types

    client = FakeClient(response(parsed={"label": "synthetic"}))
    instance = GeminiAIProvider(configured_settings(), client=client, types_module=types)
    await instance.generate_structured("synthetic prompt", schema=SimpleOutput)
    assert isinstance(client.models.calls[0]["config"], types.GenerateContentConfig)
    assert client.models.calls[0]["config"].response_json_schema["properties"] == {
        "label": {"type": "string"}
    }


def test_intent_schema_sent_to_gemini_is_compact_but_domain_validation_remains_strict():
    from app.schemas.ai_intent import AcademicIntentResult

    schema = GeminiAIProvider._response_json_schema(AcademicIntentResult)
    serialized = str(schema)
    assert "$defs" not in serialized
    assert "anyOf" not in serialized
    assert "classification_source" not in schema["properties"]
    assert "provider_error_category" not in schema["properties"]
    assert set(schema["properties"]) == set(schema["required"])
    assert set(schema["properties"]["entities"]["properties"]) == set(
        schema["properties"]["entities"]["required"]
    )
    with pytest.raises(Exception):
        AcademicIntentResult.model_validate({"intent": "academic_question", "extra": True})


@pytest.mark.anyio
async def test_invalid_and_incomplete_structured_outputs_are_rejected():
    invalid, _ = provider([response(parsed={"unexpected": "field"})])
    with pytest.raises(AIInvalidResponseError):
        await invalid.generate_structured("synthetic prompt", schema=SimpleOutput)

    incomplete, _ = provider([response(text="", parsed=None)])
    with pytest.raises(AIIncompleteResponseError):
        await incomplete.generate_structured("synthetic prompt", schema=SimpleOutput)


@pytest.mark.anyio
async def test_refusal_is_sanitized():
    instance, _ = provider([response(finish="SAFETY")])
    with pytest.raises(AIRefusalError) as error:
        await instance.generate_text("synthetic prompt")
    assert str(error.value) == "ai_model_refused"
    assert "provider details" not in str(error.value)


@pytest.mark.anyio
@pytest.mark.parametrize(
    ("error", "expected"),
    [
        (FakeAPIError(401), AIAuthenticationError),
        (FakeAPIError(429), AIRateLimitError),
        (FakeAPIError(404), AIModelUnavailableError),
        (FakeAPIError(400, "API key not valid"), AIAuthenticationError),
    ],
)
async def test_provider_auth_model_and_rate_errors_are_sanitized(error, expected):
    instance, _ = provider([error])
    with pytest.raises(expected) as captured:
        await instance.generate_text("synthetic prompt")
    assert "private provider details" not in str(captured.value)


@pytest.mark.anyio
async def test_provider_preserves_safe_http_status_for_debug_diagnostics():
    instance, _ = provider([FakeAPIError(400, "request schema rejected with private content")])
    with pytest.raises(AIInvalidResponseError) as captured:
        await instance.generate_structured("synthetic prompt", schema=SimpleOutput)
    assert captured.value.status_code == 400
    assert str(captured.value) == "ai_invalid_response"


@pytest.mark.anyio
async def test_transient_provider_failure_retries_only_within_configured_bound():
    instance, client = provider(
        [FakeAPIError(503), response(text="recovered")],
        configured_settings(ai_max_retries=1),
    )
    result = await instance.generate_text("synthetic prompt")
    assert result.text == "recovered"
    assert len(client.models.calls) == 2


@pytest.mark.anyio
async def test_network_failure_is_sanitized_and_bounded():
    instance, client = provider(
        [ConnectionError("private transport details")],
        configured_settings(ai_max_retries=0),
    )
    with pytest.raises(AINetworkError) as captured:
        await instance.generate_text("synthetic prompt")
    assert str(captured.value) == "ai_network_unavailable"
    assert len(client.models.calls) == 1


@pytest.mark.anyio
async def test_timeout_is_bounded_and_retries_stop_at_configured_limit():
    async def slow(**kwargs):
        await asyncio.sleep(1)

    client = FakeClient()
    client.models.generate_content = slow
    instance = GeminiAIProvider(
        configured_settings(ai_request_timeout_seconds=0.01, ai_max_retries=1),
        client=client,
        types_module=FakeTypes,
    )
    with pytest.raises(AITimeoutError):
        await instance.generate_text("synthetic prompt")


def test_disabled_ai_or_missing_key_fails_before_request():
    with pytest.raises(AIConfigurationError):
        GeminiAIProvider(configured_settings(ai_enabled=False), client=FakeClient(), types_module=FakeTypes)
    with pytest.raises(AIConfigurationError):
        GeminiAIProvider(configured_settings(gemini_api_key=None), client=FakeClient(), types_module=FakeTypes)

    unmarked_client = SimpleNamespace()
    with pytest.raises(AIConfigurationError):
        GeminiAIProvider(configured_settings(), client=unmarked_client, types_module=FakeTypes)


@pytest.mark.anyio
async def test_real_sdk_client_configuration_is_constructed_without_network_call():
    instance = GeminiAIProvider(
        configured_settings(ai_test_mode=False, ai_request_timeout_seconds=2.5, ai_max_retries=2)
    )
    assert instance.model == "gemini-test-flash"
    await instance.close()
