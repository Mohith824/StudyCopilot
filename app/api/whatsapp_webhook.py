"""Secure WhatsApp Cloud API webhook verification and intake routes."""

import hmac

from fastapi import APIRouter, Query, Request, Response
from fastapi.responses import JSONResponse, PlainTextResponse

from app.config import settings
from app.services.whatsapp_webhook_service import (
    InvalidWebhookPayload,
    parse_webhook_payload,
    verify_webhook_signature,
)

router = APIRouter(prefix="/api/webhooks/whatsapp", tags=["whatsapp-webhook"])
MAX_WEBHOOK_BODY_BYTES = 1_048_576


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
async def receive_whatsapp_webhook(request: Request) -> JSONResponse:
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

    # Parsing is intentionally the end of this phase: no message content is logged or acted on.
    return JSONResponse(
        status_code=200,
        content={"status": "accepted", "messages_received": len(messages), "statuses_received": len(statuses)},
    )
