"""Synthetic tests for WhatsApp webhook authentication and parsing."""

import hashlib
import hmac
import json

from fastapi.testclient import TestClient
from pydantic import SecretStr
import pytest

from app.config import settings
from app.api.whatsapp_webhook import get_incoming_message_repository
from app.main import app
from app.services.whatsapp_webhook_service import parse_webhook_payload

client = TestClient(app)
TEST_VERIFY_TOKEN = "synthetic-verify-token"
TEST_APP_SECRET = "synthetic-app-secret"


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


def configure_webhook(monkeypatch, *, verify_token=TEST_VERIFY_TOKEN, app_secret=TEST_APP_SECRET):
    monkeypatch.setattr(settings, "whatsapp_verify_token", SecretStr(verify_token) if verify_token else None)
    monkeypatch.setattr(settings, "whatsapp_app_secret", SecretStr(app_secret) if app_secret else None)


def signature(body: bytes) -> str:
    digest = hmac.new(TEST_APP_SECRET.encode(), body, hashlib.sha256).hexdigest()
    return f"sha256={digest}"


def payload(entries=None):
    return {
        "object": "whatsapp_business_account",
        "entry": entries if entries is not None else [],
    }


def change(value):
    return {"field": "messages", "value": value}


def test_webhook_verification_succeeds(monkeypatch):
    configure_webhook(monkeypatch)
    response = client.get(
        "/api/webhooks/whatsapp",
        params={"hub.mode": "subscribe", "hub.verify_token": TEST_VERIFY_TOKEN, "hub.challenge": "challenge-123"},
    )
    assert response.status_code == 200
    assert response.text == "challenge-123"
    assert response.headers["content-type"].startswith("text/plain")


def test_webhook_verification_rejects_incorrect_token(monkeypatch):
    configure_webhook(monkeypatch)
    response = client.get(
        "/api/webhooks/whatsapp",
        params={"hub.mode": "subscribe", "hub.verify_token": "wrong-token", "hub.challenge": "123"},
    )
    assert response.status_code == 403


def test_webhook_verification_rejects_missing_parameters(monkeypatch):
    configure_webhook(monkeypatch)
    response = client.get("/api/webhooks/whatsapp", params={"hub.mode": "subscribe"})
    assert response.status_code == 400


def test_webhook_verification_returns_503_without_configuration(monkeypatch):
    configure_webhook(monkeypatch, verify_token=None)
    response = client.get(
        "/api/webhooks/whatsapp",
        params={"hub.mode": "subscribe", "hub.verify_token": "token", "hub.challenge": "123"},
    )
    assert response.status_code == 503


def test_valid_webhook_signature_is_accepted(monkeypatch):
    configure_webhook(monkeypatch)
    body = json.dumps(payload(), separators=(",", ":")).encode()
    response = client.post("/api/webhooks/whatsapp", content=body, headers={"X-Hub-Signature-256": signature(body)})
    assert response.status_code == 200
    assert response.json() == {
        "status": "accepted", "messages_received": 0, "messages_stored": 0,
        "duplicates": 0, "synthetic_messages_ignored": 0, "statuses_received": 0,
    }


def test_webhook_rejects_invalid_signature(monkeypatch):
    configure_webhook(monkeypatch)
    response = client.post(
        "/api/webhooks/whatsapp", content=b'{"object":"whatsapp_business_account","entry":[]}',
        headers={"X-Hub-Signature-256": "sha256=" + "0" * 64},
    )
    assert response.status_code == 401


def test_webhook_rejects_missing_signature(monkeypatch):
    configure_webhook(monkeypatch)
    response = client.post("/api/webhooks/whatsapp", content=b'{"object":"whatsapp_business_account","entry":[]}')
    assert response.status_code == 401


def test_tampered_webhook_body_is_rejected(monkeypatch):
    configure_webhook(monkeypatch)
    signed_body = b'{"object":"whatsapp_business_account","entry":[]}'
    tampered_body = b'{"object":"whatsapp_business_account","entry":[{}]}'
    response = client.post(
        "/api/webhooks/whatsapp", content=tampered_body,
        headers={"X-Hub-Signature-256": signature(signed_body)},
    )
    assert response.status_code == 401


def test_signed_malformed_json_is_rejected(monkeypatch):
    configure_webhook(monkeypatch)
    body = b"not json"
    response = client.post("/api/webhooks/whatsapp", content=body, headers={"X-Hub-Signature-256": signature(body)})
    assert response.status_code == 400


def test_incoming_text_message_is_parsed(monkeypatch):
    configure_webhook(monkeypatch)
    body = json.dumps(payload([{"changes": [change({
        "metadata": {"phone_number_id": "receiver-1"},
        "contacts": [{"wa_id": "15550000001", "user_id": "scoped-1"}],
        "messages": [{"id": "wamid-1", "from": "15550000001", "timestamp": "1700000000", "type": "text", "text": {"body": "Hello"}}],
    })]}]), separators=(",", ":")).encode()
    response = client.post("/api/webhooks/whatsapp", content=body, headers={"X-Hub-Signature-256": signature(body)})
    assert response.status_code == 200
    assert response.json()["messages_received"] == 1
    assert response.json()["synthetic_messages_ignored"] == 1
    messages, statuses = parse_webhook_payload(body)
    assert statuses == []
    assert messages[0].message_id == "wamid-1"
    assert messages[0].sender_phone_number == "15550000001"
    assert messages[0].business_scoped_user_id == "scoped-1"
    assert messages[0].message_type == "text"
    assert messages[0].text_content == "Hello"
    assert messages[0].timestamp == "1700000000"
    assert messages[0].receiving_phone_number_id == "receiver-1"


def test_multiple_messages_across_entries_are_counted(monkeypatch):
    configure_webhook(monkeypatch)
    entries = [
        {"changes": [change({"messages": [
            {"id": "m1", "from": "15550000001", "type": "text", "text": {"body": "one"}},
            {"id": "m2", "from": "15550000002", "type": "text", "text": {"body": "two"}},
        ]})]},
        {"changes": [change({"messages": [
            {"id": "m3", "type": "text", "text": {"body": "no sender"}},
        ]})]},
    ]
    body = json.dumps(payload(entries), separators=(",", ":")).encode()
    response = client.post("/api/webhooks/whatsapp", content=body, headers={"X-Hub-Signature-256": signature(body)})
    assert response.status_code == 200
    assert response.json()["messages_received"] == 3


def test_delivery_status_is_handled_separately(monkeypatch):
    configure_webhook(monkeypatch)
    body = json.dumps(payload([{"changes": [change({"metadata": {"phone_number_id": "receiver-1"}, "statuses": [
        {"id": "wamid-out-1", "status": "delivered", "recipient_id": "15550000001", "timestamp": "1700000001"},
    ]})]}]), separators=(",", ":")).encode()
    response = client.post("/api/webhooks/whatsapp", content=body, headers={"X-Hub-Signature-256": signature(body)})
    assert response.status_code == 200
    assert response.json()["messages_received"] == 0
    assert response.json()["statuses_received"] == 1
    messages, statuses = parse_webhook_payload(body)
    assert messages == []
    assert statuses[0].status == "delivered"
    assert statuses[0].message_id == "wamid-out-1"
    assert statuses[0].receiving_phone_number_id == "receiver-1"


def test_unsupported_message_type_is_accepted_without_text(monkeypatch):
    configure_webhook(monkeypatch)
    body = json.dumps(payload([{"changes": [change({"messages": [
        {"id": "m-audio", "type": "audio", "audio": {"id": "media-1"}},
    ]})]}]), separators=(",", ":")).encode()
    response = client.post("/api/webhooks/whatsapp", content=body, headers={"X-Hub-Signature-256": signature(body)})
    assert response.status_code == 200
    assert response.json()["messages_received"] == 1
    messages, _ = parse_webhook_payload(body)
    assert messages[0].message_type == "audio"
    assert messages[0].text_content is None


def test_webhook_post_returns_503_without_app_secret(monkeypatch):
    configure_webhook(monkeypatch, app_secret=None)
    response = client.post("/api/webhooks/whatsapp", content=b"{}")
    assert response.status_code == 503
