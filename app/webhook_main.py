"""Standalone FastAPI application exposing only the WhatsApp webhook."""

from fastapi import FastAPI

from app.api.whatsapp_webhook import router as whatsapp_webhook_router
from app.config import settings

app = FastAPI(
    title=f"{settings.app_name} WhatsApp Webhook",
    version=settings.app_version,
    description="Isolated WhatsApp webhook verification and intake application.",
    docs_url=None,
    redoc_url=None,
    openapi_url=None,
)

app.include_router(whatsapp_webhook_router)
