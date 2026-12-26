"""Synthetic, database-free coverage for the internal registration engine."""

import asyncio
from copy import deepcopy
from datetime import datetime, timezone

from bson import ObjectId
from pymongo.errors import DuplicateKeyError
import pytest

from app.database.student_repository import StudentRepository
from app.database.whatsapp_conversation_repository import WhatsAppConversationRepository
from app.schemas.whatsapp import StoredWhatsAppIncomingMessage
from app.schemas.whatsapp_conversation import ConversationState
from app.services.student_identification_service import StudentIdentificationResult
from app.services.student_registration_service import REGISTRATION_STARTED_TEXT, StudentRegistrationService
from app.services.student_service import StudentService
from app.services.whatsapp_conversation_service import ConversationStateService


class MemoryCollection:
    def __init__(self):
        self.documents = []
        self.lock = asyncio.Lock()
        self.fail = False

    @staticmethod
    def matches(document, query):
        for key, expected in query.items():
            if key == "$or":
                if not any(MemoryCollection.matches(document, item) for item in expected):
                    return False
                continue
            actual = document.get(key)
            if isinstance(expected, dict):
                if "$gt" in expected and (actual is None or not actual > expected["$gt"]):
                    return False
                if "$lte" in expected and (actual is None or not actual <= expected["$lte"]):
                    return False
                if "$ne" in expected and actual == expected["$ne"]:
                    return False
                if "$type" in expected and not isinstance(actual, str):
                    return False
            elif actual != expected:
                return False
        return True

    @staticmethod
    def apply(document, update):
        for key, value in update.get("$set", {}).items():
            document[key] = deepcopy(value)
        for key, value in update.get("$inc", {}).items():
            document[key] = document.get(key, 0) + value
        for key, value in update.get("$addToSet", {}).items():
            document.setdefault(key, [])
            if value not in document[key]:
                document[key].append(value)
        for key in update.get("$unset", {}):
            document.pop(key, None)

    async def create_index(self, *args, **kwargs):
        return "synthetic-index"

    async def insert_one(self, document):
        if self.fail:
            raise RuntimeError("synthetic database failure")
        async with self.lock:
            if "phone_number" in document and any(
                item.get("phone_number") == document["phone_number"] for item in self.documents
            ):
                raise DuplicateKeyError("duplicate synthetic phone")
            if "registration_operation_id" in document and any(
                item.get("registration_operation_id") == document["registration_operation_id"]
                for item in self.documents
            ):
                raise DuplicateKeyError("duplicate synthetic operation")
            saved = deepcopy(document)
            saved["_id"] = ObjectId()
            self.documents.append(saved)
            return type("InsertResult", (), {"inserted_id": saved["_id"]})()

    async def find_one(self, query):
        if self.fail:
            raise RuntimeError("synthetic database failure")
        async with self.lock:
            for document in self.documents:
                if self.matches(document, query):
                    return deepcopy(document)
        return None

    async def find_one_and_update(self, query, update, **kwargs):
        if self.fail:
            raise RuntimeError("synthetic database failure")
        async with self.lock:
            for document in self.documents:
                if self.matches(document, query):
                    self.apply(document, update)
                    return deepcopy(document)
        return None

    async def update_one(self, query, update):
        if self.fail:
            raise RuntimeError("synthetic database failure")
        async with self.lock:
            for document in self.documents:
                if self.matches(document, query):
                    self.apply(document, update)
                    return type("UpdateResult", (), {"modified_count": 1})()
        return type("UpdateResult", (), {"modified_count": 0})()

    async def update_many(self, query, update):
        if self.fail:
            raise RuntimeError("synthetic database failure")
        count = 0
        async with self.lock:
            for document in self.documents:
                if self.matches(document, query):
                    self.apply(document, update)
                    count += 1
        return type("UpdateResult", (), {"modified_count": count})()


class MemoryDatabase:
    def __init__(self):
        self.collections = {}

    def __getitem__(self, name):
        return self.collections.setdefault(name, MemoryCollection())


def make_message(message_id, text, **overrides):
    values = {
        "whatsapp_message_id": message_id,
        "business_account_id": "synthetic-business",
        "receiving_phone_number_id": "synthetic-phone-id",
        "sender_phone_number": "15551234567",
        "business_scoped_user_id": None,
        "message_type": "text",
        "text_content": text,
    }
    values.update(overrides)
    return StoredWhatsAppIncomingMessage(**values)


UNKNOWN = StudentIdentificationResult(status="unknown_student")


def make_service():
    database = MemoryDatabase()
    conversations = ConversationStateService(WhatsAppConversationRepository(database))
    students = StudentService(StudentRepository(database))
    return StudentRegistrationService(conversations, students), database


async def send(service, number, text, **overrides):
    return await service.process_message(
        make_message(f"synthetic-{number}", text, **overrides), UNKNOWN
    )


async def send_with_identification(service, message_id, text, identification, **overrides):
    return await service.process_message(
        make_message(message_id, text, **overrides), identification
    )


async def reach_confirmation(service):
    texts = ["REGISTER", "Riya Student", "Engineering", "3", "Math, Physics, math"]
    results = []
    for index, text in enumerate(texts):
        results.append(await send(service, f"flow-{index}", text))
    for index, text in enumerate(["DEFAULT", "DEFAULT", "DEFAULT", "DEFAULT"]):
        results.append(await send(service, f"pref-{index}", text))
    return results[-1]


@pytest.mark.anyio
async def test_registration_requires_register_and_confirm_and_creates_validated_profile():
    service, database = make_service()
    result = await reach_confirmation(service)
    assert result.current_state == ConversationState.AWAITING_CONFIRMATION
    assert "Defaults used:" in result.reply_text
    assert "No profile has been created yet" in result.reply_text
    assert "saved temporarily" in REGISTRATION_STARTED_TEXT
    assert "permanent student profile is created only after" in REGISTRATION_STARTED_TEXT
    assert database["students"].documents == []

    completed = await send(service, "confirm-1", "cOnFiRm")
    profile = database["students"].documents[0]
    assert completed.registration_completed is True
    assert completed.current_state == ConversationState.COMPLETED
    assert profile["name"] == "Riya Student"
    assert profile["phone_number"] == "+15551234567"
    assert profile["semester"] == 3
    assert [subject.casefold() for subject in profile["subjects"]] == ["math", "physics"]
    assert profile["preferences"]["study_start"] == "08:00:00"
    assert profile["timezone"] == "Asia/Kolkata"
    assert profile["created_at"].utcoffset().total_seconds() == 0


@pytest.mark.anyio
async def test_invalid_answers_do_not_advance_and_valid_answers_resume():
    service, _ = make_service()
    await send(service, "start", "REGISTER")
    invalid = await send(service, "bad-name", "   ")
    assert invalid.current_state == ConversationState.AWAITING_NAME
    assert invalid.reply_text == "Please enter your name."
    good = await send(service, "good-name", "Riya")
    assert good.current_state == ConversationState.AWAITING_DEPARTMENT
    await send(service, "department", "Engineering")
    invalid_semester = await send(service, "bad-sem", "3.5")
    assert invalid_semester.current_state == ConversationState.AWAITING_SEMESTER
    assert "whole number" in invalid_semester.reply_text


@pytest.mark.anyio
async def test_conversation_and_preference_substep_survive_service_recreation():
    service, database = make_service()
    await reach_confirmation(service)
    restarted = StudentRegistrationService(
        ConversationStateService(WhatsAppConversationRepository(database)),
        StudentService(StudentRepository(database)),
    )
    result = await send(restarted, "confirm-after-restart", "CONFIRM")
    assert result.registration_completed
    assert len(database["students"].documents) == 1


@pytest.mark.anyio
async def test_help_cancel_and_restart_keep_profiles_untouched():
    service, database = make_service()
    help_result = await send(service, "help", "HELP")
    assert "Send REGISTER" in help_result.reply_text
    await send(service, "start", "REGISTER")
    reset = await send(service, "restart", "RESTART")
    assert reset.current_state == ConversationState.NEW
    await send(service, "start-again", "REGISTER")
    cancelled = await send(service, "cancel", "CANCEL")
    assert cancelled.current_state == ConversationState.CANCELLED
    assert database["students"].documents == []


@pytest.mark.anyio
async def test_matching_existing_profile_is_not_disclosed_or_modified():
    service, database = make_service()
    existing = await service.students.create({
        "name": "Private Existing Name",
        "phone_number": "+15551234567",
        "department": "Private Dept",
        "semester": 2,
        "subjects": [],
    })
    result = await service.process_message(
        make_message("match", "REGISTER"),
        StudentIdentificationResult(
            status="existing_student_profile_match", matched_student_id=existing["id"]
        ),
    )
    assert "Private Existing Name" not in result.reply_text
    assert "Private Dept" not in result.reply_text
    assert len(database["students"].documents) == 1


@pytest.mark.anyio
async def test_missing_conflicting_and_business_id_only_registration_are_blocked():
    service, database = make_service()
    missing = await service.process_message(
        make_message("missing", "REGISTER", sender_phone_number=None),
        StudentIdentificationResult(status="missing_sender_identity"),
    )
    conflict = await service.process_message(
        make_message("conflict", "REGISTER", identity_conflict=True),
        StudentIdentificationResult(status="identity_conflict_or_ambiguity"),
    )
    scoped_only = await service.process_message(
        make_message("scoped", "REGISTER", sender_phone_number=None, business_scoped_user_id="scoped-user"),
        UNKNOWN,
    )
    assert "safely verify" in missing.reply_text
    assert "safely verify" in conflict.reply_text
    assert "valid phone number" in scoped_only.reply_text
    assert database["whatsapp_conversations"].documents == []


@pytest.mark.anyio
async def test_duplicate_message_does_not_advance_registration_twice():
    service, database = make_service()
    first = await send(service, "same-message", "REGISTER")
    replay = await send(service, "same-message", "REGISTER")
    assert first.conversation_id == replay.conversation_id
    assert replay.current_state == ConversationState.AWAITING_NAME
    assert "already handled" in replay.reply_text
    assert database["whatsapp_conversations"].documents[0]["state_version"] == 1


@pytest.mark.anyio
async def test_interrupted_profile_creation_recovers_by_stable_operation_id():
    service, database = make_service()
    await reach_confirmation(service)
    base = service.students

    class FailsAfterInsertOnce:
        def __init__(self):
            self.repository = base.repository
            self.failed = False

        async def create_for_registration(self, data, operation_id):
            result = await base.create_for_registration(data, operation_id)
            if not self.failed:
                self.failed = True
                raise RuntimeError("synthetic lost acknowledgement")
            return result

        async def get_by_registration_operation_id(self, operation_id):
            return await base.get_by_registration_operation_id(operation_id)

    service.students = FailsAfterInsertOnce()
    uncertain = await send(service, "confirm-first", "CONFIRM")
    assert not uncertain.registration_completed
    assert len(database["students"].documents) == 1
    recovered = await send(service, "confirm-retry", "CONFIRM")
    assert recovered.registration_completed
    assert len(database["students"].documents) == 1
    assert database["whatsapp_conversations"].documents[0]["finalization_status"] == "completed"


@pytest.mark.anyio
async def test_duplicate_confirm_after_completion_does_not_create_second_profile():
    service, database = make_service()
    await reach_confirmation(service)
    await send(service, "confirm-once", "CONFIRM")
    duplicate = await send(service, "confirm-once", "CONFIRM")
    assert duplicate.registration_completed
    assert len(database["students"].documents) == 1


@pytest.mark.anyio
async def test_completed_confirmation_replay_with_fresh_profile_match_returns_completed_state():
    service, database = make_service()
    await reach_confirmation(service)
    confirmation = make_message("original-confirm", "CONFIRM")
    first = await service.process_message(confirmation, UNKNOWN)
    profile = database["students"].documents[0]
    assert first.registration_completed
    fresh_match = StudentIdentificationResult(
        status="existing_student_profile_match", matched_student_id=str(profile["_id"])
    )
    replay = await service.process_message(confirmation, fresh_match)
    assert replay.current_state == ConversationState.COMPLETED
    assert replay.registration_completed
    assert replay.student_id == str(profile["_id"])
    assert len(database["students"].documents) == 1


@pytest.mark.anyio
async def test_new_service_recovers_after_insert_with_fresh_identification():
    service, database = make_service()
    await reach_confirmation(service)
    original_students = service.students

    class FailAfterInsert:
        def __init__(self):
            self.repository = original_students.repository

        async def create_for_registration(self, data, operation_id):
            await original_students.create_for_registration(data, operation_id)
            raise RuntimeError("synthetic failure before conversation completion")

    service.students = FailAfterInsert()
    first = await send(service, "interrupted-confirm", "CONFIRM")
    assert not first.registration_completed
    assert len(database["students"].documents) == 1

    restarted = StudentRegistrationService(
        ConversationStateService(WhatsAppConversationRepository(database)),
        StudentService(StudentRepository(database)),
    )
    profile = database["students"].documents[0]
    fresh_match = StudentIdentificationResult(
        status="existing_student_profile_match", matched_student_id=str(profile["_id"])
    )
    recovered = await send_with_identification(
        restarted, "confirmation-retry", "CONFIRM", fresh_match
    )
    assert recovered.registration_completed
    assert recovered.current_state == ConversationState.COMPLETED
    assert len(database["students"].documents) == 1


@pytest.mark.anyio
async def test_recovery_rejects_mismatched_operation_marker():
    service, database = make_service()
    await reach_confirmation(service)
    original_students = service.students

    class FailAfterInsert:
        def __init__(self):
            self.repository = original_students.repository

        async def create_for_registration(self, data, operation_id):
            await original_students.create_for_registration(data, operation_id)
            raise RuntimeError("synthetic failure before completion")

    service.students = FailAfterInsert()
    await send(service, "confirmation", "CONFIRM")
    database["whatsapp_conversations"].documents[0]["finalization_operation_id"] = "unrelated-operation"
    restarted = StudentRegistrationService(
        ConversationStateService(WhatsAppConversationRepository(database)), original_students
    )
    profile = database["students"].documents[0]
    result = await send_with_identification(
        restarted,
        "confirmation-retry",
        "CONFIRM",
        StudentIdentificationResult(
            status="existing_student_profile_match", matched_student_id=str(profile["_id"])
        ),
    )
    assert not result.registration_completed
    assert "safely verify" in result.reply_text
    assert len(database["students"].documents) == 1


@pytest.mark.anyio
async def test_recovery_rejects_changed_phone_and_conflicting_identity():
    service, database = make_service()
    scoped = {"business_scoped_user_id": "synthetic-scoped-user"}
    for index, value in enumerate(
        ["REGISTER", "Riya", "Engineering", "3", "Math", "DEFAULT", "DEFAULT", "DEFAULT", "DEFAULT"]
    ):
        await send(service, f"scoped-{index}", value, **scoped)
    original_students = service.students

    class FailAfterInsert:
        def __init__(self):
            self.repository = original_students.repository

        async def create_for_registration(self, data, operation_id):
            await original_students.create_for_registration(data, operation_id)
            raise RuntimeError("synthetic failure before completion")

    service.students = FailAfterInsert()
    await send(service, "scoped-confirm", "CONFIRM", **scoped)
    restarted = StudentRegistrationService(
        ConversationStateService(WhatsAppConversationRepository(database)), original_students
    )
    changed_phone = await send(
        restarted,
        "changed-phone",
        "CONFIRM",
        **scoped,
        sender_phone_number="15557654321",
    )
    conflict = await send(
        restarted, "conflicting-sender", "CONFIRM", **scoped, identity_conflict=True
    )
    assert not changed_phone.registration_completed
    assert not conflict.registration_completed
    assert "safely verify" in changed_phone.reply_text
    assert "safely verify" in conflict.reply_text
    assert database["whatsapp_conversations"].documents[0]["finalization_status"] == "in_progress"
    assert len(database["students"].documents) == 1


@pytest.mark.anyio
async def test_concurrent_recovery_completes_once():
    service, database = make_service()
    await reach_confirmation(service)
    original_students = service.students

    class FailAfterInsert:
        def __init__(self):
            self.repository = original_students.repository

        async def create_for_registration(self, data, operation_id):
            await original_students.create_for_registration(data, operation_id)
            raise RuntimeError("synthetic failure before completion")

    service.students = FailAfterInsert()
    await send(service, "interrupted", "CONFIRM")
    restarted = StudentRegistrationService(
        ConversationStateService(WhatsAppConversationRepository(database)), original_students
    )
    profile = database["students"].documents[0]
    fresh_match = StudentIdentificationResult(
        status="existing_student_profile_match", matched_student_id=str(profile["_id"])
    )
    results = await asyncio.gather(
        send_with_identification(restarted, "retry-a", "CONFIRM", fresh_match),
        send_with_identification(restarted, "retry-b", "CONFIRM", fresh_match),
    )
    assert any(result.registration_completed for result in results)
    assert len(database["students"].documents) == 1
    assert database["whatsapp_conversations"].documents[0]["current_state"] == ConversationState.COMPLETED.value


@pytest.mark.anyio
async def test_concurrent_first_confirmations_create_only_one_profile():
    service, database = make_service()
    await reach_confirmation(service)
    results = await asyncio.gather(
        send(service, "first-confirm-a", "CONFIRM"),
        send(service, "first-confirm-b", "CONFIRM"),
    )
    assert len(database["students"].documents) == 1
    assert any(result.registration_completed for result in results)


@pytest.mark.anyio
async def test_expired_in_progress_finalization_is_not_discarded_and_can_recover():
    service, database = make_service()
    await reach_confirmation(service)
    original_students = service.students

    class FailAfterInsert:
        def __init__(self):
            self.repository = original_students.repository

        async def create_for_registration(self, data, operation_id):
            await original_students.create_for_registration(data, operation_id)
            raise RuntimeError("synthetic failure before completion")

    service.students = FailAfterInsert()
    await send(service, "interrupted", "CONFIRM")
    database["whatsapp_conversations"].documents[0]["expires_at"] = datetime(
        2000, 1, 1, tzinfo=timezone.utc
    )
    restarted = StudentRegistrationService(
        ConversationStateService(WhatsAppConversationRepository(database)), original_students
    )
    profile = database["students"].documents[0]
    result = await send_with_identification(
        restarted,
        "expired-retry",
        "CONFIRM",
        StudentIdentificationResult(
            status="existing_student_profile_match", matched_student_id=str(profile["_id"])
        ),
    )
    assert result.registration_completed
    assert result.current_state == ConversationState.COMPLETED
    assert len(database["students"].documents) == 1


@pytest.mark.anyio
async def test_database_errors_propagate_without_claiming_success():
    service, database = make_service()
    database["whatsapp_conversations"].fail = True
    with pytest.raises(RuntimeError, match="synthetic database failure"):
        await send(service, "register-db-fail", "REGISTER")
    assert database["students"].documents == []


@pytest.mark.anyio
async def test_confirmation_rejects_invalid_final_profile_without_persisting():
    service, database = make_service()
    await send(service, "s", "REGISTER")
    await send(service, "n", "Riya")
    await send(service, "d", "Engineering")
    await send(service, "sem", "3")
    await send(service, "subjects", "Math")
    await send(service, "start-time", "20:00")
    invalid_end = await send(service, "end-time", "19:00")
    assert invalid_end.current_state == ConversationState.AWAITING_STUDY_PREFERENCES
    assert "later than study start" in invalid_end.reply_text
    assert database["students"].documents == []
