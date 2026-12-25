"""HTTPX-mocked tests for the outgoing WhatsApp messaging service."""

import httpx
import pytest

from app.config import Settings
from app.services.whatsapp_messaging_service import (
    WhatsAppAPIError,
    WhatsAppAuthenticationError,
    WhatsAppConfigurationError,
    WhatsAppInvalidRecipientError,
    WhatsAppMessagingService,
    WhatsAppRateLimitError,
    WhatsAppRequestTimeoutError,
    WhatsAppUnexpectedResponseError,
)

TEST_TOKEN = "synthetic-access-token"


def configured_settings(**overrides) -> Settings:
    values = {
        "_env_file": None,
        "whatsapp_access_token": TEST_TOKEN,
        "whatsapp_phone_number_id": "phone-id-123",
        "whatsapp_api_version": "v99.0",
    }
    values.update(overrides)
    return Settings(**values)


async def mocked_service(handler, config=None):
    client = httpx.AsyncClient(transport=httpx.MockTransport(handler))
    return WhatsAppMessagingService(config or configured_settings(), client=client), client


@pytest.mark.anyio
async def test_send_text_builds_request_and_returns_message_id():
    async def handler(request):
        assert str(request.url) == "https://graph.facebook.com/v99.0/phone-id-123/messages"
        assert request.headers["authorization"] == f"Bearer {TEST_TOKEN}"
        body = await request.aread()
        assert b'"type":"text"' in body
        assert b'"body":"Hello"' in body
        return httpx.Response(200, json={"messages": [{"id": "wamid.accepted-text"}]})

    service, client = await mocked_service(handler)
    try:
        assert await service.send_text("15551234567", "Hello") == "wamid.accepted-text"
    finally:
        await client.aclose()


@pytest.mark.anyio
async def test_send_template_builds_approved_template_request():
    async def handler(request):
        body = await request.aread()
        assert b'"type":"template"' in body
        assert b'"name":"approved_notice"' in body
        assert b'"code":"en_US"' in body
        return httpx.Response(200, json={"messages": [{"id": "wamid.accepted-template"}]})

    service, client = await mocked_service(handler)
    try:
        assert await service.send_template("15551234567", "approved_notice") == "wamid.accepted-template"
    finally:
        await client.aclose()


@pytest.mark.anyio
async def test_missing_configuration_fails_before_http_request():
    service, client = await mocked_service(
        lambda request: httpx.Response(200, json={"messages": [{"id": "unexpected"}]}),
        configured_settings(whatsapp_access_token=None),
    )
    try:
        with pytest.raises(WhatsAppConfigurationError):
            await service.send_text("15551234567", "hello")
    finally:
        await client.aclose()


@pytest.mark.anyio
async def test_authentication_failure_is_classified_without_exposing_response_body():
    async def handler(request):
        return httpx.Response(401, json={"error": {"message": f"bad {TEST_TOKEN}"}})

    service, client = await mocked_service(handler)
    try:
        with pytest.raises(WhatsAppAuthenticationError) as error:
            await service.send_text("15551234567", "private content")
        assert TEST_TOKEN not in str(error.value)
        assert "private content" not in str(error.value)
    finally:
        await client.aclose()


@pytest.mark.anyio
async def test_rate_limit_is_classified():
    async def handler(request):
        return httpx.Response(429, json={"error": {"message": "rate limited"}})

    service, client = await mocked_service(handler)
    try:
        with pytest.raises(WhatsAppRateLimitError):
            await service.send_text("15551234567", "hello")
    finally:
        await client.aclose()


@pytest.mark.anyio
async def test_request_timeout_is_reported_as_uncertain_and_not_retried():
    calls = 0

    async def handler(request):
        nonlocal calls
        calls += 1
        raise httpx.ReadTimeout("synthetic timeout", request=request)

    service, client = await mocked_service(handler)
    try:
        with pytest.raises(WhatsAppRequestTimeoutError, match="acceptance is unknown"):
            await service.send_text("15551234567", "hello")
        assert calls == 1
    finally:
        await client.aclose()


@pytest.mark.anyio
async def test_invalid_success_response_is_rejected():
    async def handler(request):
        return httpx.Response(200, json={"messages": []})

    service, client = await mocked_service(handler)
    try:
        with pytest.raises(WhatsAppUnexpectedResponseError):
            await service.send_text("15551234567", "hello")
    finally:
        await client.aclose()


@pytest.mark.anyio
async def test_invalid_recipient_is_rejected_before_http_request():
    async def handler(request):
        raise AssertionError("invalid recipient must not be sent")

    service, client = await mocked_service(handler)
    try:
        with pytest.raises(WhatsAppInvalidRecipientError):
            await service.send_text("+15551234567", "hello")
    finally:
        await client.aclose()


@pytest.mark.anyio
async def test_meta_invalid_recipient_error_is_classified():
    async def handler(request):
        return httpx.Response(400, json={"error": {"code": 131030, "message": "private API detail"}})

    service, client = await mocked_service(handler)
    try:
        with pytest.raises(WhatsAppInvalidRecipientError) as error:
            await service.send_text("15551234567", "hello")
        assert "private API detail" not in str(error.value)
    finally:
        await client.aclose()


@pytest.mark.anyio
async def test_network_failure_is_classified_without_automatic_retry():
    calls = 0

    async def handler(request):
        nonlocal calls
        calls += 1
        raise httpx.ConnectError("synthetic connection error", request=request)

    service, client = await mocked_service(handler)
    try:
        from app.services.whatsapp_messaging_service import WhatsAppNetworkError

        with pytest.raises(WhatsAppNetworkError, match="acceptance is unknown"):
            await service.send_text("15551234567", "hello")
        assert calls == 1
    finally:
        await client.aclose()


def test_secret_is_masked_in_settings_representation():
    config = configured_settings()
    assert TEST_TOKEN not in repr(config.whatsapp_access_token)
    assert TEST_TOKEN not in repr(config)
    service = WhatsAppMessagingService(config)
    assert TEST_TOKEN not in repr(service)
