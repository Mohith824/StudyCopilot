"""Student identity matching and worker integration tests with synthetic records."""

import json
from datetime import datetime, timezone

from bson import ObjectId
import pytest

from app.database.student_repository import StudentRepository
from app.database.whatsapp_student_identity_repository import WhatsAppStudentIdentityRepository
from app.schemas.whatsapp import StoredWhatsAppIncomingMessage
from app.services.phone_normalization import normalize_phone
from app.services.student_identification_service import StudentIdentificationService
from app.services.whatsapp_message_processing_service import WhatsAppMessageProcessingService
from app.services.whatsapp_webhook_service import parse_webhook_payload


class FakeCursor:
    def __init__(self, items):
        self.items = items

    async def to_list(self, length):
        return self.items[:length]


class FakeStudentCollection:
    def __init__(self, students=None):
        self.students = list(students or [])
        self.last_query = None
        self.fail = False

    async def find_one(self, query):
        if self.fail:
            raise RuntimeError("synthetic student database failure")
        self.last_query = query
        if "_id" in query:
            return next((item for item in self.students if item["_id"] == query["_id"]), None)
        return next((item for item in self.students if item["phone_number"] == query.get("phone_number")), None)

    def find(self, query):
        if self.fail:
            raise RuntimeError("synthetic student database failure")
        self.last_query = query
        return FakeCursor([item for item in self.students if item["phone_number"] == query.get("phone_number")])


class FakeStudentDatabase:
    def __init__(self, collection):
        self.collection = collection

    def __getitem__(self, name):
        assert name == "students"
        return self.collection


class FakeIdentityRepository:
    def __init__(self, links=None):
        self.links = links or {}
        self.lookups = []
        self.fail = False

    async def find_active_verified_identity(
        self,
        *,
        business_account_id,
        receiving_phone_number_id,
        identity_kind,
        identity_key,
    ):
        if self.fail:
            raise RuntimeError("synthetic identity database failure")
        key = (business_account_id, receiving_phone_number_id, identity_kind, identity_key)
        self.lookups.append(key)
        return self.links.get(key)


class FakeIdentityCollection:
    def __init__(self):
        self.query = None

    async def find_one(self, query):
        self.query = query
        return {"business_scoped_user_id": "scoped-a", "verified": True}


class FakeIdentityDatabase:
    def __init__(self, collection):
        self.collection = collection

    def __getitem__(self, name):
        assert name == "whatsapp_student_identity_links"
        return self.collection


def student(phone, *, student_id=None):
    return {"_id": student_id or ObjectId(), "phone_number": phone, "name": "Synthetic Student"}


def stored_message(**overrides):
    fields = {
        "whatsapp_message_id": "wamid-identification-1",
        "business_account_id": "business-a",
        "business_scoped_user_id": None,
        "sender_phone_number": "15551234567",
        "receiving_phone_number_id": "phone-a",
        "message_type": "text",
        "text_content": "Synthetic hello",
        "received_at": datetime.now(timezone.utc),
    }
    fields.update(overrides)
    return StoredWhatsAppIncomingMessage(**fields)


@pytest.mark.anyio
async def test_phone_number_without_plus_matches_existing_student_as_unverified():
    assert normalize_phone("1 (555) 123-4567") == "+15551234567"
    profile = student("+15551234567")
    collection = FakeStudentCollection([profile])
    repository = StudentRepository(FakeStudentDatabase(collection))
    assert await repository.get_student_by_phone("15551234567") == profile
    result = await StudentIdentificationService(repository).identify(stored_message())
    assert result.status == "existing_student_profile_match"
    assert result.matched_student_id == str(profile["_id"])
    assert result.linkage_status == "unverified"
    assert collection.last_query == {"phone_number": "+15551234567"}


@pytest.mark.anyio
async def test_unknown_student_and_missing_sender_are_distinct():
    repository = StudentRepository(FakeStudentDatabase(FakeStudentCollection()))
    service = StudentIdentificationService(repository)
    unknown = await service.identify(stored_message(sender_phone_number="15550000001"))
    missing = await service.identify(stored_message(sender_phone_number=None, business_scoped_user_id=None))
    assert unknown.status == "unknown_student"
    assert missing.status == "missing_sender_identity"


@pytest.mark.anyio
async def test_business_scoped_ids_are_looked_up_with_business_account_scope():
    profile_a = student("+15550000001")
    profile_b = student("+15550000002")
    students = FakeStudentCollection([profile_a, profile_b])
    student_repo = StudentRepository(FakeStudentDatabase(students))
    identities = FakeIdentityRepository({
        ("business-a", "phone-a", "business_scoped_user_id", "same-scoped-id"): {
            "student_id": str(profile_a["_id"]), "verification_status": "verified", "is_active": True,
        },
        ("business-b", "phone-a", "business_scoped_user_id", "same-scoped-id"): {
            "student_id": str(profile_b["_id"]), "verification_status": "verified", "is_active": True,
        },
    })
    service = StudentIdentificationService(student_repo, identities)

    first = await service.identify(stored_message(sender_phone_number=None, business_scoped_user_id="same-scoped-id"))
    second = await service.identify(stored_message(
        sender_phone_number=None,
        business_account_id="business-b",
        business_scoped_user_id="same-scoped-id",
    ))
    assert first.matched_student_id == str(profile_a["_id"])
    assert second.matched_student_id == str(profile_b["_id"])
    assert first.linkage_status == second.linkage_status == "verified"
    assert identities.lookups == [
        ("business-a", "phone-a", "business_scoped_user_id", "same-scoped-id"),
        ("business-b", "phone-a", "business_scoped_user_id", "same-scoped-id"),
    ]


@pytest.mark.anyio
async def test_unlinked_business_scoped_id_is_unknown_and_not_auto_linked():
    identities = FakeIdentityRepository()
    service = StudentIdentificationService(
        StudentRepository(FakeStudentDatabase(FakeStudentCollection())), identities
    )
    result = await service.identify(stored_message(sender_phone_number=None, business_scoped_user_id="new-id"))
    assert result.status == "unknown_student"
    assert result.matched_student_id is None
    assert identities.lookups == [("business-a", "phone-a", "business_scoped_user_id", "new-id")]


@pytest.mark.anyio
async def test_verified_link_repository_query_requires_full_scope_and_active_status():
    collection = FakeIdentityCollection()
    repository = WhatsAppStudentIdentityRepository(FakeIdentityDatabase(collection))
    await repository.find_active_verified_identity(
        business_account_id="business-a",
        receiving_phone_number_id="phone-a",
        identity_kind="business_scoped_user_id",
        identity_key="scoped-a",
    )
    assert collection.query["business_account_id"] == "business-a"
    assert collection.query["receiving_phone_number_id"] == "phone-a"
    assert collection.query["identity_kind"] == "business_scoped_user_id"
    assert collection.query["identity_key"] == "scoped-a"
    assert collection.query["verification_status"] == "verified"
    assert collection.query["is_active"] is True
    assert "verified_at" in collection.query
    assert "$or" in collection.query


@pytest.mark.anyio
async def test_conflicting_contact_identity_produces_no_student_match():
    repository = StudentRepository(FakeStudentDatabase(FakeStudentCollection([student("+15551234567")])))
    result = await StudentIdentificationService(repository).identify(
        stored_message(identity_conflict=True)
    )
    assert result.status == "identity_conflict_or_ambiguity"
    assert result.matched_student_id is None


@pytest.mark.anyio
async def test_phone_and_verified_scoped_link_to_different_students_is_conflict():
    phone_profile = student("+15551234567")
    other_profile = student("+15550000002")
    student_repo = StudentRepository(FakeStudentDatabase(FakeStudentCollection([phone_profile, other_profile])))
    identities = FakeIdentityRepository({
        ("business-a", "phone-a", "business_scoped_user_id", "scoped-a"): {
            "student_id": str(other_profile["_id"]),
            "verification_status": "verified",
            "is_active": True,
        },
    })
    result = await StudentIdentificationService(student_repo, identities).identify(
        stored_message(business_scoped_user_id="scoped-a")
    )
    assert result.status == "identity_conflict_or_ambiguity"
    assert result.matched_student_id is None


@pytest.mark.anyio
async def test_ambiguous_phone_records_return_conflict():
    profiles = [student("+15551234567"), student("+15551234567")]
    repository = StudentRepository(FakeStudentDatabase(FakeStudentCollection(profiles)))
    result = await StudentIdentificationService(repository).identify(stored_message())
    assert result.status == "identity_conflict_or_ambiguity"


def test_mismatched_and_ambiguous_webhook_contacts_are_not_guessed():
    mismatched = {
        "object": "whatsapp_business_account",
        "entry": [{"id": "business-a", "changes": [{"value": {
            "contacts": [{"wa_id": "15550000009", "user_id": "unrelated-id"}],
            "messages": [{"id": "mismatch", "from": "15550000001", "type": "text", "text": {"body": "x"}}],
        }}]}],
    }
    ambiguous = {
        "object": "whatsapp_business_account",
        "entry": [{"id": "business-a", "changes": [{"value": {
            "contacts": [
                {"wa_id": "15550000001", "user_id": "scoped-a"},
                {"wa_id": "15550000001", "user_id": "scoped-b"},
            ],
            "messages": [{"id": "ambiguous", "from": "15550000001", "type": "text", "text": {"body": "x"}}],
        }}]}],
    }
    mismatch_result, _ = parse_webhook_payload(json.dumps(mismatched).encode())
    ambiguous_result, _ = parse_webhook_payload(json.dumps(ambiguous).encode())
    assert mismatch_result[0].identity_conflict is True
    assert mismatch_result[0].business_scoped_user_id is None
    assert ambiguous_result[0].identity_conflict is True


@pytest.mark.anyio
async def test_student_database_failure_is_propagated_for_worker_retry():
    collection = FakeStudentCollection()
    collection.fail = True
    service = StudentIdentificationService(StudentRepository(FakeStudentDatabase(collection)))
    with pytest.raises(RuntimeError, match="synthetic student database failure"):
        await service.identify(stored_message())


class QueueRepository:
    def __init__(self, message):
        self.message = message
        self.state = "received"
        self.attempts = 0
        self.completion_fields = None

    async def recover_expired_leases(self, **kwargs):
        return 0

    async def claim_next(self, worker_id, **kwargs):
        if self.state != "received":
            return None
        self.state = "processing"
        self.attempts += 1
        data = self.message.model_dump()
        data.update({
            "processing_status": "processing",
            "attempt_count": self.attempts,
            "claim_token": "synthetic-claim-token",
            "worker_id": worker_id,
            "processing_lease_expires_at": datetime.now(timezone.utc).replace(year=2030),
        })
        return data

    async def mark_completed(self, receiver, message_id, token, **kwargs):
        assert token == "synthetic-claim-token"
        self.state = "completed"
        self.completion_fields = kwargs
        return True

    async def record_failure(self, *args, **kwargs):
        self.state = "received"
        return True


@pytest.mark.anyio
async def test_worker_stores_identification_result_and_does_not_reprocess_completed_message():
    profile = student("+15551234567")
    student_repo = StudentRepository(FakeStudentDatabase(FakeStudentCollection([profile])))
    identification = StudentIdentificationService(student_repo)
    queue = QueueRepository(stored_message())
    worker = WhatsAppMessageProcessingService(queue, student_identification_service=identification)

    assert await worker.process_one() is True
    assert queue.state == "completed"
    assert queue.completion_fields["identification_status"] == "existing_student_profile_match"
    assert queue.completion_fields["matched_student_id"] == str(profile["_id"])
    assert queue.completion_fields["identity_linkage_status"] == "unverified"
    assert await worker.process_one() is False
    assert queue.attempts == 1


def test_pre_identification_stored_messages_receive_compatible_defaults():
    older_document = {
        "whatsapp_message_id": "old-message",
        "receiving_phone_number_id": "phone-a",
        "message_type": "text",
        "processing_status": "completed",
        "attempt_count": 1,
    }
    record = StoredWhatsAppIncomingMessage.model_validate(older_document)
    assert record.identification_status == "not_attempted"
    assert record.matched_student_id is None
    assert record.identity_linkage_status == "unverified"
