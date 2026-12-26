"""Tests for the isolated webhook-only FastAPI application."""

import hashlib
import hmac
import json

from fastapi.testclient import TestClient
from pydantic import SecretStr
import pytest

from app.api.whatsapp_webhook import get_incoming_message_repository
from app.config import settings
from app.webhook_main import app

client = TestClient(app)
VERIFY_TOKEN = "webhook-app-test-token"
APP_SECRET = "webhook-app-test-secret"


class MemoryInboxRepository:
    async def insert_if_new(self, message):
        return True


@pytest.fixture(autouse=True)
def inject_in_memory_inbox(monkeypatch):
    monkeypatch.setattr(settings, "whatsapp_business_account_id", "test-business-id")
    monkeypatch.setattr(settings, "whatsapp_phone_number_id", "test-phone-id")
    app.dependency_overrides[get_incoming_message_repository] = lambda: MemoryInboxRepository()
    yield
    app.dependency_overrides.pop(get_incoming_message_repository, None)


def configure(monkeypatch):
    monkeypatch.setattr(settings, "whatsapp_verify_token", SecretStr(VERIFY_TOKEN))
    monkeypatch.setattr(settings, "whatsapp_app_secret", SecretStr(APP_SECRET))


def signed(body: bytes) -> str:
    digest = hmac.new(APP_SECRET.encode(), body, hashlib.sha256).hexdigest()
    return f"sha256={digest}"


def test_isolated_app_webhook_verification_works(monkeypatch):
    configure(monkeypatch)
    response = client.get(
        "/api/webhooks/whatsapp",
        params={"hub.mode": "subscribe", "hub.verify_token": VERIFY_TOKEN, "hub.challenge": "isolated-check"},
    )
    assert response.status_code == 200
    assert response.text == "isolated-check"


def test_isolated_app_accepts_signed_incoming_message(monkeypatch):
    configure(monkeypatch)
    body = json.dumps({
        "object": "whatsapp_business_account",
        "entry": [{"changes": [{"value": {"messages": [
            {"id": "wamid.synthetic", "type": "text", "text": {"body": "Synthetic message"}},
        ]}}]}],
    }, separators=(",", ":")).encode()
    response = client.post("/api/webhooks/whatsapp", content=body, headers={"X-Hub-Signature-256": signed(body)})
    assert response.status_code == 200
    assert response.json() == {
        "status": "accepted", "messages_received": 1, "messages_stored": 0,
        "duplicates": 0, "synthetic_messages_ignored": 1, "statuses_received": 0,
    }


def test_isolated_app_rejects_invalid_signature(monkeypatch):
    configure(monkeypatch)
    body = b'{"object":"whatsapp_business_account","entry":[]}'
    response = client.post(
        "/api/webhooks/whatsapp", content=body,
        headers={"X-Hub-Signature-256": "sha256=" + "0" * 64},
    )
    assert response.status_code == 401


def test_isolated_app_has_no_student_routes():
    assert client.get("/api/students/not-a-route").status_code == 404
    assert client.post("/api/students", json={}).status_code == 404


def test_isolated_app_disables_api_documentation():
    for path in ("/docs", "/redoc", "/openapi.json"):
        assert client.get(path).status_code == 404
