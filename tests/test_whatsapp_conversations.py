"""Conversation repository and state service tests with a synthetic Mongo double."""

import asyncio
from copy import deepcopy
from datetime import datetime, timedelta, timezone

from pymongo.errors import DuplicateKeyError
import pytest

from app.database.whatsapp_conversation_repository import WhatsAppConversationRepository
from app.schemas.whatsapp import StoredWhatsAppIncomingMessage
from app.schemas.whatsapp_conversation import (
    ConversationState,
    TemporaryRegistrationData,
    WhatsAppConversation,
)
from app.services.student_identification_service import StudentIdentificationResult
from app.services.whatsapp_conversation_service import (
    ConcurrentConversationUpdate,
    ConflictingConversationIdentity,
    ConversationExpired,
    ConversationStateService,
    DuplicateConversationMessage,
    InvalidConversationTransition,
    MissingConversationIdentity,
)


class UpdateResult:
    def __init__(self, modified_count):
        self.modified_count = modified_count


class MemoryConversationCollection:
    def __init__(self):
        self.documents = {}
        self.indexes = []
        self.lock = asyncio.Lock()
        self.fail = False

    async def create_index(self, keys, **options):
        self.indexes.append((keys, options))
        return options.get("name", "conversation-index")

    @staticmethod
    def matches(document, query):
        for key, expected in query.items():
            if key == "$or":
                if not any(MemoryConversationCollection.matches(document, clause) for clause in expected):
                    return False
                continue
            actual = document.get(key, _MISSING)
            if isinstance(expected, dict):
                for operator, value in expected.items():
                    if operator == "$lte" and (actual is _MISSING or actual is None or not actual <= value):
                        return False
                    if operator == "$gt" and (actual is _MISSING or actual is None or not actual > value):
                        return False
                    if operator == "$ne" and (
                        actual == value or (isinstance(actual, list) and value in actual)
                    ):
                        return False
            elif actual != expected:
                return False
        return True

    @staticmethod
    def apply(document, update):
        for key, value in update.get("$set", {}).items():
            document[key] = deepcopy(value)
        for key, amount in update.get("$inc", {}).items():
            document[key] = document.get(key, 0) + amount
        for key, value in update.get("$addToSet", {}).items():
            document.setdefault(key, [])
            if value not in document[key]:
                document[key].append(value)
        for key in update.get("$unset", {}):
            document.pop(key, None)

    async def insert_one(self, document):
        if self.fail:
            raise RuntimeError("synthetic MongoDB failure")
        async with self.lock:
            for existing in self.documents.values():
                if (
                    existing.get("is_active")
                    and document.get("is_active")
                    and all(existing.get(key) == document.get(key) for key in (
                        "business_account_id", "receiving_phone_number_id", "identity_kind", "identity_key"
                    ))
                ):
                    raise DuplicateKeyError("active identity already exists")
            self.documents[document["conversation_id"]] = deepcopy(document)

    async def find_one(self, query):
        if self.fail:
            raise RuntimeError("synthetic MongoDB failure")
        async with self.lock:
            for document in self.documents.values():
                if self.matches(document, query):
                    return deepcopy(document)
        return None

    async def find_one_and_update(self, query, update, *, return_document=None):
        if self.fail:
            raise RuntimeError("synthetic MongoDB failure")
        async with self.lock:
            for document in self.documents.values():
                if self.matches(document, query):
                    self.apply(document, update)
                    return deepcopy(document)
        return None

    async def update_many(self, query, update):
        if self.fail:
            raise RuntimeError("synthetic MongoDB failure")
        count = 0
        async with self.lock:
            for document in self.documents.values():
                if self.matches(document, query):
                    self.apply(document, update)
                    count += 1
        return UpdateResult(count)


_MISSING = object()


class MemoryDatabase:
    def __init__(self):
        self.collection = MemoryConversationCollection()

    def __getitem__(self, name):
        assert name == "whatsapp_conversations"
        return self.collection


def make_message(**overrides):
    values = {
        "whatsapp_message_id": "wamid-conversation-1",
        "business_account_id": "business-a",
        "receiving_phone_number_id": "phone-a",
        "sender_phone_number": "15551234567",
        "business_scoped_user_id": None,
        "message_type": "text",
        "text_content": "Synthetic hello",
        "received_at": datetime(2025, 1, 1, tzinfo=timezone.utc),
    }
    values.update(overrides)
    return StoredWhatsAppIncomingMessage(**values)


def make_service(*, expiration_seconds=3600):
    database = MemoryDatabase()
    repository = WhatsAppConversationRepository(database)
    return ConversationStateService(repository, expiration_seconds), repository, database.collection


@pytest.mark.anyio
async def test_conversation_creation_and_active_retrieval():
    service, repository, collection = make_service()
    now = datetime(2025, 1, 1, tzinfo=timezone.utc)
    first, created = await service.get_or_create_for_message(
        make_message(), initial_message_id="message-1", now=now
    )
    existing, created_again = await service.get_or_create_for_message(
        make_message(whatsapp_message_id="message-2"), initial_message_id="message-2", now=now
    )
    assert created is True
    assert created_again is False
    assert first.conversation_id == existing.conversation_id
    assert first.current_state == ConversationState.NEW
    assert first.identity_kind == "phone_number"
    assert first.identity_key == "+15551234567"
    assert first.expires_at == now + timedelta(seconds=3600)
    assert len(collection.documents) == 1
    assert await repository.get_active(service.identity_for_message(make_message()), now=now) is not None


@pytest.mark.anyio
async def test_valid_state_transition_persists_temporary_data_and_version():
    service, _, _ = make_service()
    conversation, _ = await service.get_or_create_for_message(make_message(), initial_message_id="m1")
    updated = await service.advance(
        conversation,
        message_id="m2",
        next_state=ConversationState.AWAITING_NAME,
        temporary_registration_data=TemporaryRegistrationData(name="Synthetic Name"),
    )
    assert updated.current_state == ConversationState.AWAITING_NAME
    assert updated.temporary_registration_data.name == "Synthetic Name"
    assert updated.state_version == 1
    assert updated.last_processed_message_id == "m2"


@pytest.mark.anyio
async def test_invalid_state_transition_is_rejected_without_write():
    service, _, collection = make_service()
    conversation, _ = await service.get_or_create_for_message(make_message(), initial_message_id="m1")
    with pytest.raises(InvalidConversationTransition):
        await service.advance(conversation, message_id="m2", next_state=ConversationState.AWAITING_SEMESTER)
    assert next(iter(collection.documents.values()))["state_version"] == 0


@pytest.mark.anyio
async def test_duplicate_active_conversations_are_prevented_under_concurrency():
    service, _, collection = make_service()
    first, second = await asyncio.gather(
        service.get_or_create_for_message(make_message(), initial_message_id="m1"),
        service.get_or_create_for_message(make_message(whatsapp_message_id="m2"), initial_message_id="m2"),
    )
    assert first[0].conversation_id == second[0].conversation_id
    assert sorted([first[1], second[1]]) == [False, True]
    assert len(collection.documents) == 1


@pytest.mark.anyio
async def test_duplicate_message_cannot_advance_twice_even_after_later_messages():
    service, _, _ = make_service()
    conversation, _ = await service.get_or_create_for_message(make_message(), initial_message_id="m1")
    conversation = await service.advance(
        conversation, message_id="m2", next_state=ConversationState.AWAITING_NAME
    )
    conversation = await service.advance(
        conversation, message_id="m3", next_state=ConversationState.AWAITING_DEPARTMENT
    )
    with pytest.raises(DuplicateConversationMessage):
        await service.advance(conversation, message_id="m2", next_state=ConversationState.AWAITING_SEMESTER)


@pytest.mark.anyio
async def test_concurrent_state_updates_use_optimistic_versioning():
    service, _, _ = make_service()
    conversation, _ = await service.get_or_create_for_message(make_message(), initial_message_id="m1")
    results = await asyncio.gather(
        service.advance(conversation, message_id="m2", next_state=ConversationState.AWAITING_NAME),
        service.advance(conversation, message_id="m3", next_state=ConversationState.AWAITING_NAME),
        return_exceptions=True,
    )
    assert sum(isinstance(result, WhatsAppConversation) for result in results) == 1
    assert sum(isinstance(result, ConcurrentConversationUpdate) for result in results) == 1


@pytest.mark.anyio
async def test_expired_conversation_is_recognized_and_replaced():
    service, repository, collection = make_service(expiration_seconds=10)
    start = datetime(2025, 1, 1, tzinfo=timezone.utc)
    old, _ = await service.get_or_create_for_message(make_message(), initial_message_id="m1", now=start)
    assert await repository.get_active(
        service.identity_for_message(make_message()), now=start + timedelta(seconds=11)
    ) is None
    old_document = collection.documents[old.conversation_id]
    assert old_document["current_state"] == ConversationState.EXPIRED.value
    assert old_document["is_active"] is False
    new, created = await service.get_or_create_for_message(
        make_message(whatsapp_message_id="m2"), initial_message_id="m2", now=start + timedelta(seconds=11)
    )
    assert created is True
    assert new.conversation_id != old.conversation_id


@pytest.mark.anyio
async def test_cancellation_clears_temporary_data_and_deactivates_conversation():
    service, _, collection = make_service()
    conversation, _ = await service.get_or_create_for_message(make_message(), initial_message_id="m1")
    conversation = await service.advance(
        conversation,
        message_id="m2",
        next_state=ConversationState.AWAITING_NAME,
        temporary_registration_data=TemporaryRegistrationData(name="Temporary Name"),
    )
    cancelled = await service.cancel(conversation, message_id="m3")
    assert cancelled.current_state == ConversationState.CANCELLED
    assert cancelled.is_active is False
    assert cancelled.temporary_registration_data.name is None
    assert collection.documents[cancelled.conversation_id]["is_active"] is False


@pytest.mark.anyio
async def test_reset_clears_temporary_data_and_returns_to_new_state():
    service, _, _ = make_service()
    conversation, _ = await service.get_or_create_for_message(make_message(), initial_message_id="m1")
    conversation = await service.advance(
        conversation,
        message_id="m2",
        next_state=ConversationState.AWAITING_NAME,
        temporary_registration_data=TemporaryRegistrationData(name="Temporary Name"),
    )
    reset = await service.reset(conversation, message_id="m3")
    assert reset.current_state == ConversationState.NEW
    assert reset.temporary_registration_data.name is None
    assert reset.state_version == conversation.state_version + 1


def test_missing_and_conflicting_sender_identities_are_rejected():
    with pytest.raises(MissingConversationIdentity):
        ConversationStateService.identity_for_message(
            make_message(sender_phone_number=None, business_scoped_user_id=None)
        )
    with pytest.raises(ConflictingConversationIdentity):
        ConversationStateService.identity_for_message(make_message(identity_conflict=True))


@pytest.mark.anyio
async def test_phone_match_does_not_link_student_unless_identification_is_verified():
    service, _, _ = make_service()
    unverified = StudentIdentificationResult(
        status="existing_student_profile_match",
        matched_student_id="student-object-id",
        linkage_status="unverified",
    )
    first, _ = await service.get_or_create_for_message(make_message(), identification=unverified)
    assert first.linked_student_id is None
    assert first.identity_linkage_status == "unverified"

    verified_message = make_message(
        whatsapp_message_id="message-verified",
        business_scoped_user_id="scoped-user-a",
    )
    verified, _ = await service.get_or_create_for_message(
        verified_message,
        identification=StudentIdentificationResult(
            status="existing_student_profile_match",
            matched_student_id="verified-student-id",
            linkage_status="verified",
        ),
    )
    assert verified.linked_student_id == "verified-student-id"
    assert verified.identity_linkage_status == "verified"


@pytest.mark.anyio
async def test_phone_and_scoped_id_are_distinct_identity_kinds_and_business_scoped():
    service, _, collection = make_service()
    phone_conversation, _ = await service.get_or_create_for_message(make_message())
    scoped_conversation, _ = await service.get_or_create_for_message(
        make_message(whatsapp_message_id="m2", business_scoped_user_id="same-user-id")
    )
    other_business_conversation, _ = await service.get_or_create_for_message(
        make_message(
            whatsapp_message_id="m3",
            business_account_id="business-b",
            business_scoped_user_id="same-user-id",
        )
    )
    assert len({phone_conversation.conversation_id, scoped_conversation.conversation_id, other_business_conversation.conversation_id}) == 3
    assert phone_conversation.identity_kind == "phone_number"
    assert scoped_conversation.identity_kind == "business_scoped_user_id"


@pytest.mark.anyio
async def test_database_failure_is_propagated():
    service, _, collection = make_service()
    collection.fail = True
    with pytest.raises(RuntimeError, match="synthetic MongoDB failure"):
        await service.get_or_create_for_message(make_message())


@pytest.mark.anyio
async def test_repository_builds_active_unique_identity_index():
    service, repository, collection = make_service()
    await repository.ensure_indexes()
    keys, options = collection.indexes[0]
    assert [key for key, _ in keys] == [
        "business_account_id", "receiving_phone_number_id", "identity_kind", "identity_key"
    ]
    assert options["unique"] is True
    assert options["partialFilterExpression"] == {"is_active": True}
