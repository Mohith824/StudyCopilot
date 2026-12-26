"""Synthetic persistence and account-scope tests for authenticated webhooks."""

import hashlib
import hmac
import json
import asyncio
from datetime import datetime, timezone

from fastapi import HTTPException
from fastapi.testclient import TestClient
from pydantic import SecretStr
from pymongo.errors import DuplicateKeyError
import pytest

from app.api.whatsapp_webhook import get_incoming_message_repository
from app.config import settings
from app.database.whatsapp_incoming_message_repository import WhatsAppIncomingMessageRepository
from app.schemas.whatsapp import StoredWhatsAppIncomingMessage
from app.webhook_main import app

client = TestClient(app)
TEST_SECRET = "storage-test-secret"
TEST_BUSINESS = "business-test-1"
TEST_PHONE = "phone-test-1"


class MemoryInboxRepository:
    """Atomic insert-if-absent test double mirroring the Mongo unique index."""

    def __init__(self):
        self.records = {}
        self.unavailable = False

    async def insert_if_new(self, message):
        if self.unavailable:
            raise RuntimeError("synthetic database unavailable")
        key = (message.receiving_phone_number_id, message.whatsapp_message_id)
        if key in self.records:
            return False
        self.records[key] = message.model_copy(deep=True)
        return True


repository = MemoryInboxRepository()


@pytest.fixture(autouse=True)
def configure_and_inject(monkeypatch):
    repository.records.clear()
    repository.unavailable = False
    monkeypatch.setattr(settings, "whatsapp_verify_token", SecretStr("storage-verify-token"))
    monkeypatch.setattr(settings, "whatsapp_app_secret", SecretStr(TEST_SECRET))
    monkeypatch.setattr(settings, "whatsapp_business_account_id", TEST_BUSINESS)
    monkeypatch.setattr(settings, "whatsapp_phone_number_id", TEST_PHONE)
    app.dependency_overrides[get_incoming_message_repository] = lambda: repository
    yield
    app.dependency_overrides.pop(get_incoming_message_repository, None)


def make_payload(messages, *, business_id=TEST_BUSINESS, phone_id=TEST_PHONE):
    return {
        "object": "whatsapp_business_account",
        "entry": [{"id": business_id, "changes": [{"field": "messages", "value": {
            "metadata": {"phone_number_id": phone_id},
            "messages": messages,
        }}]}],
    }


def post_payload(payload, *, valid_signature=True):
    body = json.dumps(payload, separators=(",", ":")).encode()
    digest = hmac.new(TEST_SECRET.encode(), body, hashlib.sha256).hexdigest()
    signature = f"sha256={digest}" if valid_signature else "sha256=" + "0" * 64
    return client.post("/api/webhooks/whatsapp", content=body, headers={"X-Hub-Signature-256": signature})


def one_text_message(message_id="wamid-incoming-1", timestamp="1700000000"):
    return {
        "id": message_id,
        "from": "15550000001",
        "user_id": "business-user-1",
        "timestamp": timestamp,
        "type": "text",
        "text": {"body": "Synthetic private message"},
    }


def test_valid_message_is_persisted_with_utc_timestamps():
    response = post_payload(make_payload([one_text_message()]))
    assert response.status_code == 200
    assert response.json()["messages_stored"] == 1
    record = repository.records[(TEST_PHONE, "wamid-incoming-1")]
    assert record.sender_phone_number == "+15550000001"
    assert record.business_scoped_user_id == "business-user-1"
    assert record.text_content == "Synthetic private message"
    assert record.processing_status == "received"
    assert record.source_authenticated is True
    assert record.synthetic_source is True  # configured test mode
    assert record.original_message_timestamp == datetime(2023, 11, 14, 22, 13, 20, tzinfo=timezone.utc)
    assert record.received_at.tzinfo is not None
    assert record.received_at.utcoffset().total_seconds() == 0


def test_duplicate_redelivery_does_not_overwrite_processing_state():
    payload = make_payload([one_text_message()])
    first = post_payload(payload)
    assert first.status_code == 200
    record = repository.records[(TEST_PHONE, "wamid-incoming-1")]
    repository.records[(TEST_PHONE, "wamid-incoming-1")] = record.model_copy(update={"processing_status": "completed"})

    duplicate = post_payload(payload)
    assert duplicate.status_code == 200
    assert duplicate.json()["duplicates"] == 1
    assert repository.records[(TEST_PHONE, "wamid-incoming-1")].processing_status == "completed"


def test_duplicate_redelivery_cannot_clear_synthetic_provenance_after_mode_change(monkeypatch):
    payload = make_payload([one_text_message()])
    assert post_payload(payload).status_code == 200
    record = repository.records[(TEST_PHONE, "wamid-incoming-1")]
    assert record.synthetic_source is True

    # A later config change and valid duplicate do not update the insert-once row.
    monkeypatch.setattr(settings, "whatsapp_outgoing_test_mode", False)
    duplicate = post_payload(payload)
    assert duplicate.status_code == 200
    saved = repository.records[(TEST_PHONE, "wamid-incoming-1")]
    assert saved.synthetic_source is True
    assert saved.source_authenticated is True


def test_multiple_messages_are_stored_individually():
    response = post_payload(make_payload([one_text_message("wamid-1"), one_text_message("wamid-2")] ))
    assert response.status_code == 200
    assert response.json()["messages_stored"] == 2
    assert len(repository.records) == 2


def test_database_unavailability_returns_retryable_503():
    repository.unavailable = True
    response = post_payload(make_payload([one_text_message()]))
    assert response.status_code == 503
    assert response.json() == {"detail": "Incoming messages could not be stored"}


def test_unsupported_message_type_is_persisted_without_text():
    response = post_payload(make_payload([{"id": "wamid-audio", "type": "audio", "timestamp": "1700000000"}]))
    assert response.status_code == 200
    record = repository.records[(TEST_PHONE, "wamid-audio")]
    assert record.message_type == "audio"
    assert record.text_content is None


def test_invalid_webhook_signature_never_persists_message():
    response = post_payload(make_payload([one_text_message()]), valid_signature=False)
    assert response.status_code == 401
    assert repository.records == {}


def test_mismatched_business_account_or_receiver_is_rejected():
    response = post_payload(make_payload([one_text_message()], business_id="other-business"))
    assert response.status_code == 403
    assert repository.records == {}


def test_unscoped_dashboard_sample_is_ignored_as_synthetic():
    payload = make_payload([one_text_message()], business_id=None, phone_id=None)
    response = post_payload(payload)
    assert response.status_code == 200
    assert response.json()["synthetic_messages_ignored"] == 1
    assert repository.records == {}


def test_placeholder_dashboard_scope_is_ignored_as_synthetic():
    payload = make_payload(
        [one_text_message()],
        business_id="WHATSAPP_BUSINESS_ACCOUNT_ID",
        phone_id="PHONE_NUMBER_ID",
    )
    response = post_payload(payload)
    assert response.status_code == 200
    assert response.json()["synthetic_messages_ignored"] == 1
    assert repository.records == {}


def test_database_dependency_unavailable_returns_503(monkeypatch):
    def unavailable():
        raise HTTPException(status_code=503, detail="Database is unavailable")

    app.dependency_overrides[get_incoming_message_repository] = unavailable
    response = post_payload(make_payload([one_text_message()]))
    assert response.status_code == 503
    assert repository.records == {}


class FakeMongoCollection:
    def __init__(self):
        self.documents = {}
        self.index_args = []
        self.lock = asyncio.Lock()

    async def create_index(self, keys, **kwargs):
        self.index_args.append((keys, kwargs))
        return kwargs.get("name")

    async def insert_one(self, document):
        key = (document["receiving_phone_number_id"], document["whatsapp_message_id"])
        async with self.lock:
            if key in self.documents:
                raise DuplicateKeyError("synthetic duplicate")
            self.documents[key] = dict(document)

    async def find_one(self, query, projection):
        key = (query["receiving_phone_number_id"], query["whatsapp_message_id"])
        document = self.documents.get(key)
        return {"_id": "synthetic-id"} if document else None


class FakeMongoDatabase:
    def __init__(self, collection):
        self.collection = collection

    def __getitem__(self, name):
        assert name in {"whatsapp_incoming_messages", "whatsapp_incoming_processing_locks"}
        return self.collection


@pytest.mark.anyio
async def test_repository_creates_compound_unique_index_and_concurrent_duplicates_are_idempotent():
    collection = FakeMongoCollection()
    repo = WhatsAppIncomingMessageRepository(FakeMongoDatabase(collection))
    await repo.ensure_indexes()
    keys, options = collection.index_args[0]
    assert keys == [("receiving_phone_number_id", 1), ("whatsapp_message_id", 1)]
    assert options["unique"] is True

    record = StoredWhatsAppIncomingMessage(
        whatsapp_message_id="wamid-concurrent",
        receiving_phone_number_id=TEST_PHONE,
        message_type="text",
        text_content="synthetic",
    )
    results = await asyncio.gather(repo.insert_if_new(record), repo.insert_if_new(record))
    assert sorted(results) == [False, True]
    assert len(collection.documents) == 1

    key = (TEST_PHONE, "wamid-concurrent")
    collection.documents[key]["processing_status"] = "processed"
    assert await repo.insert_if_new(record) is False
    assert collection.documents[key]["processing_status"] == "processed"
