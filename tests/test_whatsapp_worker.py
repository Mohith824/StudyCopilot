"""Worker lifecycle and atomic repository tests using synthetic Mongo doubles."""

import asyncio
from copy import deepcopy
from datetime import datetime, timedelta, timezone

import pytest

from app.config import Settings
from app.database.whatsapp_incoming_message_repository import WhatsAppIncomingMessageRepository
from app.schemas.whatsapp import StoredWhatsAppIncomingMessage
from app.services.whatsapp_message_processing_service import WhatsAppMessageProcessingService
from app.workers.whatsapp_worker import run_worker_loop


class UpdateResult:
    def __init__(self, modified_count):
        self.modified_count = modified_count


class AtomicMemoryCollection:
    """Small atomic Mongo-like test double for the repository's update operators."""

    def __init__(self):
        self.documents = {}
        self.lock = asyncio.Lock()
        self.fail = False

    async def insert_one(self, document):
        if self.fail:
            raise RuntimeError("synthetic database failure")
        key = (document["receiving_phone_number_id"], document["whatsapp_message_id"])
        async with self.lock:
            if key in self.documents:
                from pymongo.errors import DuplicateKeyError

                raise DuplicateKeyError("duplicate test message")
            self.documents[key] = deepcopy(document)

    async def create_index(self, keys, **kwargs):
        return kwargs.get("name", "synthetic-index")

    @staticmethod
    def _matches(document, query):
        for key, expected in query.items():
            if key == "$or":
                if not any(AtomicMemoryCollection._matches(document, clause) for clause in expected):
                    return False
                continue
            if key == "$and":
                if not all(AtomicMemoryCollection._matches(document, clause) for clause in expected):
                    return False
                continue
            actual = document.get(key, _MISSING)
            if isinstance(expected, dict):
                for operator, value in expected.items():
                    if operator == "$exists" and ((actual is not _MISSING) != value):
                        return False
                    if operator in ("$lt", "$lte", "$gt", "$gte"):
                        if actual is _MISSING or actual is None:
                            return False
                        if operator == "$lt" and not actual < value:
                            return False
                        if operator == "$lte" and not actual <= value:
                            return False
                        if operator == "$gt" and not actual > value:
                            return False
                        if operator == "$gte" and not actual >= value:
                            return False
            elif actual != expected:
                return False
        return True

    @staticmethod
    def _apply(document, update):
        for key, value in update.get("$set", {}).items():
            document[key] = value
        for key, value in update.get("$inc", {}).items():
            document[key] = document.get(key, 0) + value
        for key in update.get("$unset", {}):
            document.pop(key, None)

    async def find_one(self, query, projection=None):
        if self.fail:
            raise RuntimeError("synthetic database failure")
        async with self.lock:
            for document in self.documents.values():
                if self._matches(document, query):
                    if projection is not None:
                        return {key: value for key, value in document.items() if key in projection}
                    return deepcopy(document)
        return None

    async def find_one_and_update(self, query, update, *, sort=None, return_document=None):
        if self.fail:
            raise RuntimeError("synthetic database failure")
        async with self.lock:
            candidates = [doc for doc in self.documents.values() if self._matches(doc, query)]
            if not candidates:
                return None
            candidates.sort(key=lambda doc: doc.get("received_at"))
            document = candidates[0]
            self._apply(document, update)
            return deepcopy(document)

    async def update_one(self, query, update):
        if self.fail:
            raise RuntimeError("synthetic database failure")
        async with self.lock:
            for document in self.documents.values():
                if self._matches(document, query):
                    self._apply(document, update)
                    return UpdateResult(1)
        return UpdateResult(0)

    async def update_many(self, query, update):
        if self.fail:
            raise RuntimeError("synthetic database failure")
        count = 0
        async with self.lock:
            for document in self.documents.values():
                if self._matches(document, query):
                    self._apply(document, update)
                    count += 1
        return UpdateResult(count)


_MISSING = object()


class MemoryDatabase:
    def __init__(self):
        self.collection = AtomicMemoryCollection()

    def __getitem__(self, name):
        assert name == "whatsapp_incoming_messages"
        return self.collection


def new_record(message_id="wamid-worker-1", message_type="text", text="Synthetic message"):
    return StoredWhatsAppIncomingMessage(
        whatsapp_message_id=message_id,
        receiving_phone_number_id="phone-id-test",
        message_type=message_type,
        text_content=text,
        received_at=datetime(2025, 1, 1, tzinfo=timezone.utc),
    )


async def seeded_repository(*records):
    database = MemoryDatabase()
    repository = WhatsAppIncomingMessageRepository(database)
    for record in records:
        assert await repository.insert_if_new(record)
    return repository, database.collection


@pytest.mark.anyio
async def test_worker_claims_next_message_atomically():
    repository, collection = await seeded_repository(new_record())
    claimed = await repository.claim_next("worker-a", now=datetime(2025, 1, 2, tzinfo=timezone.utc))
    assert claimed["processing_status"] == "processing"
    assert claimed["attempt_count"] == 1
    assert claimed["worker_id"] == "worker-a"
    assert claimed["claim_token"]
    assert claimed["processing_lease_expires_at"].utcoffset().total_seconds() == 0
    assert len(collection.documents) == 1


@pytest.mark.anyio
async def test_concurrent_workers_cannot_claim_the_same_message():
    repository, _ = await seeded_repository(new_record())
    now = datetime(2025, 1, 2, tzinfo=timezone.utc)
    first, second = await asyncio.gather(
        repository.claim_next("worker-a", now=now),
        repository.claim_next("worker-b", now=now),
    )
    assert sum(claim is not None for claim in (first, second)) == 1


@pytest.mark.anyio
async def test_placeholder_processor_marks_valid_text_message_completed():
    repository, collection = await seeded_repository(new_record())
    service = WhatsAppMessageProcessingService(repository, config=Settings(_env_file=None), worker_id="worker-test")
    assert await service.process_one() is True
    document = next(iter(collection.documents.values()))
    assert document["processing_status"] == "completed"
    assert document["completed_at"].utcoffset().total_seconds() == 0
    assert document["attempt_count"] == 1


@pytest.mark.anyio
async def test_processing_failure_schedules_bounded_retry():
    repository, collection = await seeded_repository(new_record(message_type="image", text=None))
    config = Settings(_env_file=None, whatsapp_worker_max_attempts=3, whatsapp_worker_retry_base_seconds=4)
    service = WhatsAppMessageProcessingService(repository, config=config)
    await service.process_one()
    document = next(iter(collection.documents.values()))
    assert document["processing_status"] == "received"
    assert document["error_info"] == "unsupported_message_type"
    assert document["next_retry_at"] > datetime.now(timezone.utc)
    assert document["next_retry_at"] <= datetime.now(timezone.utc) + timedelta(seconds=5)
    assert "claim_token" not in document


@pytest.mark.anyio
async def test_retry_is_not_claimed_before_eligible_timestamp():
    repository, collection = await seeded_repository(new_record())
    now = datetime(2025, 1, 2, tzinfo=timezone.utc)
    claim = await repository.claim_next("worker-a", now=now, max_attempts=3)
    assert claim is not None
    assert await repository.record_failure(
        "phone-id-test", "wamid-worker-1", claim["claim_token"], "temporary_error",
        max_attempts=3, base_retry_seconds=10, max_retry_seconds=20, now=now,
    )
    assert await repository.claim_next("worker-b", now=now + timedelta(seconds=9), max_attempts=3) is None
    retry = await repository.claim_next("worker-b", now=now + timedelta(seconds=10), max_attempts=3)
    assert retry["attempt_count"] == 2
    assert collection.documents[("phone-id-test", "wamid-worker-1")]["processing_status"] == "processing"


@pytest.mark.anyio
async def test_maximum_retry_count_becomes_terminal_failure():
    repository, collection = await seeded_repository(new_record(message_type="audio", text=None))
    config = Settings(_env_file=None, whatsapp_worker_max_attempts=1)
    await WhatsAppMessageProcessingService(repository, config=config).process_one()
    document = next(iter(collection.documents.values()))
    assert document["processing_status"] == "failed"
    assert document["attempt_count"] == 1
    assert "next_retry_at" not in document


@pytest.mark.anyio
async def test_expired_lease_is_recovered_and_stale_worker_cannot_update_new_claim():
    repository, collection = await seeded_repository(new_record())
    start = datetime(2025, 1, 2, tzinfo=timezone.utc)
    stale_claim = await repository.claim_next("worker-old", lease_seconds=5, now=start)
    assert stale_claim is not None
    recovery_time = start + timedelta(seconds=6)
    assert await repository.recover_expired_leases(max_attempts=3, now=recovery_time) == 1
    new_claim = await repository.claim_next("worker-new", now=recovery_time, max_attempts=3)
    assert new_claim is not None
    assert new_claim["claim_token"] != stale_claim["claim_token"]
    assert not await repository.mark_completed(
        "phone-id-test", "wamid-worker-1", stale_claim["claim_token"], now=recovery_time
    )
    assert await repository.mark_completed(
        "phone-id-test", "wamid-worker-1", new_claim["claim_token"], now=recovery_time
    )
    assert collection.documents[("phone-id-test", "wamid-worker-1")]["processing_status"] == "completed"


@pytest.mark.anyio
async def test_expired_lease_at_maximum_attempts_becomes_failed():
    repository, collection = await seeded_repository(new_record())
    start = datetime(2025, 1, 2, tzinfo=timezone.utc)
    await repository.claim_next("worker-old", lease_seconds=1, max_attempts=1, now=start)
    await repository.recover_expired_leases(max_attempts=1, now=start + timedelta(seconds=2))
    document = next(iter(collection.documents.values()))
    assert document["processing_status"] == "failed"
    assert document["error_info"] == "processing_lease_expired"


@pytest.mark.anyio
async def test_database_failure_surfaces_from_repository():
    repository, collection = await seeded_repository(new_record())
    collection.fail = True
    with pytest.raises(RuntimeError, match="synthetic database failure"):
        await repository.claim_next("worker-test")


def test_message_timestamps_are_normalized_to_utc():
    offset = timezone(timedelta(hours=5, minutes=30))
    message = StoredWhatsAppIncomingMessage(
        whatsapp_message_id="wamid-time",
        receiving_phone_number_id="phone-id-test",
        message_type="text",
        received_at=datetime(2025, 1, 1, 5, 30, tzinfo=offset),
    )
    assert message.received_at.tzinfo is timezone.utc
    assert message.received_at == datetime(2025, 1, 1, tzinfo=timezone.utc)


@pytest.mark.anyio
async def test_worker_loop_stops_gracefully_when_requested():
    stop_event = asyncio.Event()

    class StopAfterPoll:
        async def process_one(self):
            stop_event.set()
            return False

    await run_worker_loop(StopAfterPoll(), stop_event, polling_interval=60)
    assert stop_event.is_set()
