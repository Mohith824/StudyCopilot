"""Synthetic tests for scoped operator-approved WhatsApp identity linkages."""

import asyncio
from copy import deepcopy
from datetime import datetime, timedelta, timezone

from bson import ObjectId
from pymongo.errors import DuplicateKeyError
import pytest

from app.database.student_repository import StudentRepository
from app.database.whatsapp_conversation_repository import WhatsAppConversationRepository
from app.database.whatsapp_incoming_message_repository import WhatsAppIncomingMessageRepository
from app.database.whatsapp_student_identity_repository import (
    IdentityLinkConflict,
    WhatsAppStudentIdentityRepository,
)
from app.schemas.whatsapp import StoredWhatsAppIncomingMessage
from app.schemas.whatsapp_conversation import ConversationState
from app.schemas.whatsapp_identity import WhatsAppStudentIdentityLink
from app.services.student_identification_service import (
    StudentIdentificationResult,
    StudentIdentificationService,
)
from app.services.whatsapp_conversation_service import (
    ConflictingConversationIdentity,
    ConversationStateService,
)
from app.services.whatsapp_identity_verification_service import (
    IdentityApprovalRequired,
    IdentityVerificationConflict,
    IdentityVerificationError,
    StoredMessageNotFound,
    WhatsAppIdentityVerificationService,
)


class Cursor:
    def __init__(self, documents):
        self.documents = documents

    async def to_list(self, length):
        return deepcopy(self.documents[:length])


class MemoryCollection:
    def __init__(self, documents=None, indexes=None):
        self.documents = list(deepcopy(documents or []))
        self.indexes = dict(indexes or {})
        self.lock = asyncio.Lock()

    @staticmethod
    def matches(document, query):
        for key, expected in query.items():
            if key == "$or":
                if not any(MemoryCollection.matches(document, part) for part in expected):
                    return False
                continue
            actual = document.get(key)
            if isinstance(expected, dict):
                if "$lte" in expected and (actual is None or actual > expected["$lte"]):
                    return False
                if "$gt" in expected and (actual is None or actual <= expected["$gt"]):
                    return False
                if "$exists" in expected and ((key in document) != expected["$exists"]):
                    return False
            elif actual != expected:
                return False
        return True

    async def index_information(self):
        return self.indexes

    async def drop_index(self, name):
        self.indexes.pop(name, None)

    async def create_index(self, keys, **kwargs):
        name = kwargs.get("name", "index")
        self.indexes[name] = {"key": keys, **kwargs}
        return name

    async def find_one(self, query):
        async with self.lock:
            for document in self.documents:
                if self.matches(document, query):
                    return deepcopy(document)
        return None

    def find(self, query):
        return Cursor([item for item in self.documents if self.matches(item, query)])

    async def insert_one(self, document):
        async with self.lock:
            if document.get("is_active"):
                scope = (
                    "business_account_id",
                    "receiving_phone_number_id",
                    "identity_kind",
                    "identity_key",
                )
                if any(
                    old.get("is_active")
                    and all(old.get(field) == document.get(field) for field in scope)
                    for old in self.documents
                ):
                    raise DuplicateKeyError("active identity is already present")
            self.documents.append(deepcopy(document))
            return type("InsertResult", (), {"inserted_id": ObjectId()})()

    async def find_one_and_update(self, query, update, **kwargs):
        async with self.lock:
            for document in self.documents:
                if self.matches(document, query):
                    for key, value in update.get("$set", {}).items():
                        document[key] = deepcopy(value)
                    for key, amount in update.get("$inc", {}).items():
                        document[key] = document.get(key, 0) + amount
                    return deepcopy(document)
        return None

    async def update_many(self, query, update):
        modified = 0
        async with self.lock:
            for document in self.documents:
                if self.matches(document, query):
                    for key, value in update.get("$set", {}).items():
                        document[key] = deepcopy(value)
                    for key, amount in update.get("$inc", {}).items():
                        document[key] = document.get(key, 0) + amount
                    modified += 1
        return type("UpdateResult", (), {"modified_count": modified})()


class MemoryDatabase:
    def __init__(self, *, students=None, messages=None, identities=None, identity_indexes=None):
        self.collections = {
            "students": MemoryCollection(students),
            "whatsapp_incoming_messages": MemoryCollection(messages),
            "whatsapp_student_identity_links": MemoryCollection(identities, identity_indexes),
            "whatsapp_conversations": MemoryCollection(),
        }

    def __getitem__(self, name):
        return self.collections[name]


def make_student(phone="+15551234567", *, student_id=None):
    return {
        "_id": student_id or ObjectId(),
        "name": "Synthetic Student",
        "phone_number": phone,
    }


def make_message(message_id="stored-message", **overrides):
    values = {
        "whatsapp_message_id": message_id,
        "business_account_id": "business-a",
        "receiving_phone_number_id": "receiver-a",
        "sender_phone_number": "15551234567",
        "business_scoped_user_id": None,
        "message_type": "text",
        "text_content": "Synthetic text",
        "received_at": datetime(2026, 1, 1, tzinfo=timezone.utc),
    }
    values.update(overrides)
    return StoredWhatsAppIncomingMessage(**values)


def make_context(*, students=None, messages=None, identities=None, indexes=None):
    database = MemoryDatabase(students=students, messages=messages, identities=identities, identity_indexes=indexes)
    student_repo = StudentRepository(database)
    incoming_repo = WhatsAppIncomingMessageRepository(database)
    identity_repo = WhatsAppStudentIdentityRepository(database)
    verification = WhatsAppIdentityVerificationService(
        incoming_repo,
        student_repo,
        identity_repo,
        business_account_id="business-a",
        receiving_phone_number_id="receiver-a",
    )
    identification = StudentIdentificationService(student_repo, identity_repo)
    return database, student_repo, incoming_repo, identity_repo, verification, identification


async def prepare_phone_link(database, verification, student):
    stored = make_message()
    database["whatsapp_incoming_messages"].documents.append(stored.model_dump(mode="python"))
    return await verification.approve_linkage(
        receiving_phone_number_id="receiver-a",
        message_id=stored.whatsapp_message_id,
        student_id=str(student["_id"]),
        verification_reference="case:synthetic-42",
        explicit_operator_approval=True,
    )


@pytest.mark.anyio
async def test_operator_approved_phone_linkage_and_indexes_are_scoped():
    profile = make_student()
    legacy_index = {"uq_whatsapp_identity_business_user": {"key": [("business_account_id", 1)]}}
    database, _, _, repo, verification, _ = make_context(
        students=[profile], messages=[make_message().model_dump(mode="python")], indexes=legacy_index
    )
    await repo.ensure_indexes()
    assert "uq_whatsapp_identity_business_user" not in database["whatsapp_student_identity_links"].indexes
    unique = database["whatsapp_student_identity_links"].indexes["uq_active_scoped_whatsapp_identity"]
    assert unique["unique"] is True
    assert unique["partialFilterExpression"] == {
        "is_active": True,
        "receiving_phone_number_id": {"$type": "string"},
        "identity_kind": {"$type": "string"},
        "identity_key": {"$type": "string"},
    }

    review = await verification.preview_linkage(
        receiving_phone_number_id="receiver-a",
        message_id="stored-message",
        student_id=str(profile["_id"]),
        verification_reference="case:synthetic-42",
    )
    assert review.identity_kind == "phone_number"
    assert review.phone_matches_student_profile
    assert review.revalidate_at is not None
    linkage, created = await verification.approve_linkage(
        receiving_phone_number_id="receiver-a",
        message_id="stored-message",
        student_id=str(profile["_id"]),
        verification_reference="case:synthetic-42",
        explicit_operator_approval=True,
    )
    assert created
    assert linkage.verification_status == "verified"
    assert linkage.verified_at.tzinfo is not None
    found = await repo.find_by_student_and_scope(
        str(profile["_id"]), "business-a", "receiver-a"
    )
    assert [item["identity_linkage_id"] for item in found] == [linkage.identity_linkage_id]


@pytest.mark.anyio
async def test_approval_without_explicit_operator_confirmation_is_rejected():
    profile = make_student()
    database, _, _, _, verification, _ = make_context(
        students=[profile], messages=[make_message().model_dump(mode="python")]
    )
    with pytest.raises(IdentityApprovalRequired):
        await verification.approve_linkage(
            receiving_phone_number_id="receiver-a",
            message_id="stored-message",
            student_id=str(profile["_id"]),
            verification_reference="case:synthetic-42",
            explicit_operator_approval=False,
        )
    assert not database["whatsapp_student_identity_links"].documents


@pytest.mark.anyio
async def test_unknown_student_missing_message_invalid_scope_and_mismatched_phone_are_rejected():
    profile = make_student()
    database, _, _, _, verification, _ = make_context(
        students=[profile], messages=[make_message().model_dump(mode="python")]
    )
    with pytest.raises(IdentityVerificationError, match="not found"):
        await verification.preview_linkage(
            receiving_phone_number_id="receiver-a",
            message_id="stored-message",
            student_id=str(ObjectId()),
            verification_reference="case:synthetic-42",
        )
    with pytest.raises(StoredMessageNotFound):
        await verification.preview_linkage(
            receiving_phone_number_id="receiver-a",
            message_id="missing-message",
            student_id=str(profile["_id"]),
            verification_reference="case:synthetic-42",
        )
    with pytest.raises(IdentityVerificationError, match="configured WhatsApp settings"):
        await verification.preview_linkage(
            receiving_phone_number_id="receiver-b",
            message_id="stored-message",
            student_id=str(profile["_id"]),
            verification_reference="case:synthetic-42",
        )
    database["whatsapp_incoming_messages"].documents[0]["sender_phone_number"] = "15550000000"
    with pytest.raises(IdentityVerificationConflict, match="does not match"):
        await verification.preview_linkage(
            receiving_phone_number_id="receiver-a",
            message_id="stored-message",
            student_id=str(profile["_id"]),
            verification_reference="case:synthetic-42",
        )


@pytest.mark.anyio
async def test_missing_ambiguous_or_substituted_stored_identity_is_rejected():
    profile = make_student()
    ambiguous = make_message(identity_conflict=True)
    database, _, _, _, verification, _ = make_context(
        students=[profile], messages=[ambiguous.model_dump(mode="python")]
    )
    with pytest.raises(IdentityVerificationError, match="conflicting or ambiguous"):
        await verification.preview_linkage(
            receiving_phone_number_id="receiver-a",
            message_id=ambiguous.whatsapp_message_id,
            student_id=str(profile["_id"]),
            verification_reference="case:synthetic-42",
        )
    missing = make_message("missing-identity", sender_phone_number=None, business_scoped_user_id=None)
    database["whatsapp_incoming_messages"].documents.append(missing.model_dump(mode="python"))
    with pytest.raises(IdentityVerificationError, match="no usable"):
        await verification.preview_linkage(
            receiving_phone_number_id="receiver-a",
            message_id=missing.whatsapp_message_id,
            student_id=str(profile["_id"]),
            verification_reference="case:synthetic-42",
        )


@pytest.mark.anyio
async def test_same_link_is_idempotent_but_conflicting_target_is_rejected():
    profile = make_student()
    other = make_student("+15550000002")
    database, _, _, _, verification, _ = make_context(
        students=[profile, other], messages=[make_message().model_dump(mode="python")]
    )
    args = {
        "receiving_phone_number_id": "receiver-a",
        "message_id": "stored-message",
        "student_id": str(profile["_id"]),
        "verification_reference": "case:synthetic-42",
        "explicit_operator_approval": True,
    }
    first, created = await verification.approve_linkage(**args)
    repeated, created_again = await verification.approve_linkage(**args)
    assert created and not created_again
    assert repeated.identity_linkage_id == first.identity_linkage_id
    assert len(database["whatsapp_student_identity_links"].documents) == 1

    # The same scoped identity cannot be reassigned to a different profile.
    scoped_message = make_message(
        "scoped-message", sender_phone_number=None, business_scoped_user_id="bsuid-a"
    )
    database["whatsapp_incoming_messages"].documents.append(scoped_message.model_dump(mode="python"))
    a, _ = await verification.approve_linkage(
        receiving_phone_number_id="receiver-a",
        message_id="scoped-message",
        student_id=str(profile["_id"]),
        verification_reference="case:scoped-1",
        explicit_operator_approval=True,
    )
    with pytest.raises(IdentityVerificationConflict):
        await verification.approve_linkage(
            receiving_phone_number_id="receiver-a",
            message_id="scoped-message",
            student_id=str(other["_id"]),
            verification_reference="case:scoped-2",
            explicit_operator_approval=True,
        )
    assert a.student_id == str(profile["_id"])


@pytest.mark.anyio
async def test_concurrent_duplicate_approvals_are_idempotent():
    profile = make_student()
    database, _, _, _, verification, _ = make_context(
        students=[profile], messages=[make_message().model_dump(mode="python")]
    )
    args = {
        "receiving_phone_number_id": "receiver-a",
        "message_id": "stored-message",
        "student_id": str(profile["_id"]),
        "verification_reference": "case:synthetic-42",
        "explicit_operator_approval": True,
    }
    results = await asyncio.gather(
        verification.approve_linkage(**args), verification.approve_linkage(**args)
    )
    assert sum(created for _, created in results) == 1
    assert len(database["whatsapp_student_identity_links"].documents) == 1


@pytest.mark.anyio
async def test_verified_identification_and_unverified_phone_match():
    profile = make_student()
    database, _, _, _, verification, identification = make_context(
        students=[profile], messages=[make_message().model_dump(mode="python")]
    )
    unverified = await identification.identify(make_message())
    assert unverified.status == "existing_student_profile_match"
    assert unverified.linkage_status == "unverified"
    await prepare_phone_link(database, verification, profile)
    verified = await identification.identify(make_message())
    assert verified.status == "existing_student_profile_match"
    assert verified.matched_student_id == str(profile["_id"])
    assert verified.linkage_status == "verified"


@pytest.mark.anyio
async def test_revoked_and_expired_links_do_not_grant_verified_identification():
    profile = make_student()
    database, _, _, repo, verification, identification = make_context(
        students=[profile], messages=[make_message().model_dump(mode="python")]
    )
    linkage, _ = await prepare_phone_link(database, verification, profile)
    revoked = await verification.revoke_linkage(
        linkage.identity_linkage_id, explicit_operator_approval=True
    )
    assert revoked.verification_status == "revoked"
    assert (await identification.identify(make_message())).linkage_status == "unverified"

    expired = WhatsAppStudentIdentityLink(
        student_id=str(profile["_id"]),
        business_account_id="business-a",
        receiving_phone_number_id="receiver-a",
        identity_kind="phone_number",
        identity_key="+15551234567",
        normalized_sender_phone_number="15551234567",
        verification_reference="case:expired-1",
        verified_at=datetime.now(timezone.utc) - timedelta(days=200),
        revalidate_at=datetime.now(timezone.utc) - timedelta(days=1),
    )
    database["whatsapp_student_identity_links"].documents.append(expired.model_dump(mode="python"))
    result = await identification.identify(make_message())
    assert result.status == "existing_student_profile_match"
    assert result.linkage_status == "unverified"


@pytest.mark.anyio
async def test_business_and_receiving_phone_scope_isolation_and_no_phone_fallback():
    profile = make_student()
    database, _, _, repo, verification, identification = make_context(
        students=[profile],
        messages=[make_message("bsuid-message", sender_phone_number=None, business_scoped_user_id="same-id").model_dump(mode="python")],
    )
    message = make_message("bsuid-message", sender_phone_number=None, business_scoped_user_id="same-id")
    database["whatsapp_incoming_messages"].documents[0] = message.model_dump(mode="python")
    await verification.approve_linkage(
        receiving_phone_number_id="receiver-a",
        message_id="bsuid-message",
        student_id=str(profile["_id"]),
        verification_reference="case:bsuid-1",
        explicit_operator_approval=True,
    )
    assert (await identification.identify(message)).linkage_status == "verified"
    other_business = await identification.identify(message.model_copy(update={"business_account_id": "business-b"}))
    other_receiver = await identification.identify(message.model_copy(update={"receiving_phone_number_id": "receiver-b"}))
    assert other_business.status == "unknown_student"
    assert other_receiver.status == "unknown_student"

    # A verified phone identity cannot authorize a message that carries a different
    # business-scoped identity; that lookup uses the scoped ID only.
    phone_message = make_message("phone-message")
    database["whatsapp_incoming_messages"].documents.append(phone_message.model_dump(mode="python"))
    await verification.approve_linkage(
        receiving_phone_number_id="receiver-a",
        message_id="phone-message",
        student_id=str(profile["_id"]),
        verification_reference="case:phone-1",
        explicit_operator_approval=True,
    )
    with_scoped = phone_message.model_copy(update={"business_scoped_user_id": "different-id"})
    result = await identification.identify(with_scoped)
    assert result.status == "existing_student_profile_match"
    assert result.linkage_status == "unverified"


@pytest.mark.anyio
async def test_legacy_under_scoped_link_is_not_trusted():
    legacy = {
        "business_account_id": "business-a",
        "business_scoped_user_id": "legacy-user",
        "student_id": str(ObjectId()),
        "verified": True,
    }
    database, _, _, _, _, identification = make_context(
        identities=[legacy],
    )
    message = make_message("legacy", sender_phone_number=None, business_scoped_user_id="legacy-user")
    result = await identification.identify(message)
    assert result.status == "unknown_student"
    assert result.linkage_status == "unverified"
    assert result.matched_student_id is None


@pytest.mark.anyio
async def test_conversation_upgrades_to_verified_and_revocation_blocks_cached_link():
    profile = make_student()
    database, _, _, _, verification, identification = make_context(
        students=[profile], messages=[make_message().model_dump(mode="python")]
    )
    conversations = ConversationStateService(WhatsAppConversationRepository(database))
    message = make_message("conversation-before-link")
    initial, _ = await conversations.get_or_create_for_message(message)
    assert initial.linked_student_id is None

    await prepare_phone_link(database, verification, profile)
    verified = await identification.identify(message)
    upgraded, _ = await conversations.get_or_create_for_message(
        message.model_copy(update={"whatsapp_message_id": "after-verified-link"}),
        identification=verified,
    )
    assert upgraded.conversation_id == initial.conversation_id
    assert upgraded.linked_student_id == str(profile["_id"])
    assert upgraded.identity_linkage_status == "verified"

    links = database["whatsapp_student_identity_links"].documents
    link_id = links[0]["identity_linkage_id"]
    await verification.revoke_linkage(link_id, explicit_operator_approval=True)
    unverified = await identification.identify(message)
    with pytest.raises(ConflictingConversationIdentity):
        await conversations.get_or_create_for_message(
            message.model_copy(update={"whatsapp_message_id": "after-revocation"}),
            identification=unverified,
        )
    current = await conversations.repository.get_by_id(initial.conversation_id)
    assert current.current_state == ConversationState.NEW
    assert current.linked_student_id == str(profile["_id"])
