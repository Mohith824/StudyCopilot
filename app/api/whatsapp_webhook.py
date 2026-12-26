"""Secure WhatsApp Cloud API webhook verification and intake routes."""

import hmac

from typing import Annotated

from fastapi import APIRouter, Depends, Query, Request, Response
from fastapi.responses import JSONResponse, PlainTextResponse

from app.config import settings
from app.database.connection import get_database
from app.database.whatsapp_incoming_message_repository import WhatsAppIncomingMessageRepository
from app.services.whatsapp_message_storage_service import WhatsAppMessageStorageService
from app.services.whatsapp_webhook_service import (
    InvalidWebhookPayload,
    parse_webhook_payload,
    verify_webhook_signature,
)

router = APIRouter(prefix="/api/webhooks/whatsapp", tags=["whatsapp-webhook"])
MAX_WEBHOOK_BODY_BYTES = 1_048_576


def get_incoming_message_repository(database=Depends(get_database)) -> WhatsAppIncomingMessageRepository:
    return WhatsAppIncomingMessageRepository(database)


IncomingMessageRepository = Annotated[
    WhatsAppIncomingMessageRepository,
    Depends(get_incoming_message_repository),
]

_DASHBOARD_PLACEHOLDERS = {
    "WHATSAPP_BUSINESS_ACCOUNT_ID",
    "BUSINESS_ACCOUNT_ID",
    "PHONE_NUMBER_ID",
    "YOUR_PHONE_NUMBER_ID",
}


def _is_dashboard_placeholder(value: str | None) -> bool:
    if value is None:
        return True
    normalized = value.strip().upper()
    return (
        normalized in _DASHBOARD_PLACEHOLDERS
        or (normalized.startswith("<") and normalized.endswith(">"))
        or normalized.startswith("YOUR_")
    )


@router.get("")
async def verify_whatsapp_webhook(
    mode: str | None = Query(default=None, alias="hub.mode"),
    verify_token: str | None = Query(default=None, alias="hub.verify_token"),
    challenge: str | None = Query(default=None, alias="hub.challenge"),
) -> Response:
    if not settings.whatsapp_verify_token or not settings.whatsapp_verify_token.get_secret_value().strip():
        return JSONResponse(status_code=503, content={"detail": "Webhook verification is not configured"})
    if not mode or not verify_token or challenge is None:
        return JSONResponse(status_code=400, content={"detail": "Missing webhook verification parameters"})
    expected = settings.whatsapp_verify_token.get_secret_value()
    if mode != "subscribe" or not hmac.compare_digest(verify_token, expected):
        return JSONResponse(status_code=403, content={"detail": "Webhook verification failed"})
    return PlainTextResponse(content=challenge, status_code=200)


@router.post("")
async def receive_whatsapp_webhook(request: Request, repository: IncomingMessageRepository) -> JSONResponse:
    app_secret = settings.whatsapp_app_secret
    if app_secret is None or not app_secret.get_secret_value().strip():
        return JSONResponse(status_code=503, content={"detail": "Webhook signature verification is not configured"})

    content_length = request.headers.get("content-length")
    if content_length is not None:
        try:
            if int(content_length) > MAX_WEBHOOK_BODY_BYTES:
                return JSONResponse(status_code=413, content={"detail": "Webhook request is too large"})
        except ValueError:
            return JSONResponse(status_code=400, content={"detail": "Invalid content length"})

    body_parts: list[bytes] = []
    body_size = 0
    async for part in request.stream():
        body_size += len(part)
        if body_size > MAX_WEBHOOK_BODY_BYTES:
            return JSONResponse(status_code=413, content={"detail": "Webhook request is too large"})
        body_parts.append(part)
    raw_body = b"".join(body_parts)

    signature = request.headers.get("x-hub-signature-256")
    if signature is None or not verify_webhook_signature(
        raw_body,
        signature,
        app_secret.get_secret_value(),
    ):
        return JSONResponse(status_code=401, content={"detail": "Invalid webhook signature"})

    try:
        messages, statuses = parse_webhook_payload(raw_body)
    except InvalidWebhookPayload:
        return JSONResponse(status_code=400, content={"detail": "Malformed webhook payload"})

    production_messages = []
    synthetic_messages = 0
    if messages and (
        not settings.whatsapp_business_account_id or not settings.whatsapp_phone_number_id
    ):
        return JSONResponse(status_code=503, content={"detail": "WhatsApp account scope is not configured"})
    for message in messages:
        # Meta dashboard samples can omit scope identifiers. They are acknowledged as
        # synthetic diagnostics and are never recorded as student/customer messages.
        if _is_dashboard_placeholder(message.business_account_id) or _is_dashboard_placeholder(
            message.receiving_phone_number_id
        ):
            synthetic_messages += 1
            continue
        if (
            message.business_account_id != settings.whatsapp_business_account_id
            or message.receiving_phone_number_id != settings.whatsapp_phone_number_id
        ):
            return JSONResponse(status_code=403, content={"detail": "Webhook account scope mismatch"})
        production_messages.append(message)

    inserted_count = 0
    duplicate_count = 0
    if production_messages:
        try:
            inserted_count, duplicate_count = await WhatsAppMessageStorageService(repository).store_many(
                production_messages
            )
        except InvalidWebhookPayload:
            return JSONResponse(status_code=400, content={"detail": "Malformed message timestamp"})
        except Exception:
            return JSONResponse(status_code=503, content={"detail": "Incoming messages could not be stored"})

    # Delivery statuses are deliberately not stored with incoming message records.
    return JSONResponse(
        status_code=200,
        content={
            "status": "accepted",
            "messages_received": len(messages),
            "messages_stored": inserted_count,
            "duplicates": duplicate_count,
            "synthetic_messages_ignored": synthetic_messages,
            "statuses_received": len(statuses),
        },
    )
