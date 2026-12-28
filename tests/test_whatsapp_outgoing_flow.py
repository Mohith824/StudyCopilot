"""Synthetic tests for internal routing and the default-safe outbox worker."""

from datetime import datetime, timedelta, timezone

import pytest
from pydantic import ValidationError

from app.config import Settings
from app.database.whatsapp_outgoing_message_repository import WhatsAppOutgoingMessageRepository
from app.schemas.whatsapp import StoredWhatsAppIncomingMessage
from app.schemas.whatsapp_outgoing_message import WhatsAppOutgoingMessage
from app.services.student_identification_service import StudentIdentificationResult
from app.services.whatsapp_message_router_service import WhatsAppMessageRouterService
from app.services.whatsapp_message_processing_service import WhatsAppMessageProcessingService
from app.services.whatsapp_messaging_service import (
    WhatsAppAPIError,
    WhatsAppAuthenticationError,
    WhatsAppInvalidRecipientError,
    WhatsAppPermissionError,
    WhatsAppRateLimitError,
    WhatsAppRequestTimeoutError,
)
from app.services.whatsapp_outgoing_message_service import WhatsAppOutgoingMessageService


class FakeOutgoingRepository:
    def __init__(self, message):
        self.message = message
        self.terminal = None
        self.accepted = None
        self.retry = None
        self.created = []
        self.terminal_details = {}
        self.maintenance_calls = 0
        self.specific_claim_ids = []

    async def recover_expired_leases(self, **kwargs):
        self.maintenance_calls += 1
        return 0

    async def reconcile_pending_delivery_status_events(self, **kwargs):
        self.maintenance_calls += 1
        return 0

    async def claim_next(self, *args, **kwargs):
        return self.message.model_dump(mode="python")

    async def claim_fresh_pending_by_id(self, outgoing_message_id, worker_id, **kwargs):
        self.specific_claim_ids.append(outgoing_message_id)
        if (outgoing_message_id != self.message.outgoing_message_id
                or self.message.processing_status != "pending" or self.message.attempt_count != 0):
            return None
        self.message = self.message.model_copy(update={
            "processing_status": "processing", "attempt_count": 1, "claim_token": "diagnostic-claim",
            "lease_expires_at": kwargs["now"] + timedelta(seconds=kwargs["lease_seconds"]),
        })
        return self.message.model_dump(mode="python")

    async def mark_terminal(self, message_id, token, status, reason, **kwargs):
        self.terminal = (status, reason)
        self.terminal_details = kwargs
        return True

    async def mark_accepted(self, message_id, token, meta_id, **kwargs):
        self.accepted = meta_id
        return True

    async def mark_retry(self, *args, **kwargs):
        self.retry = kwargs
        return True

    async def create_pending(self, message):
        self.created.append(message)
        return message, True


class FakePreferences:
    def __init__(self, opted_out=False):
        self.opted_out = opted_out

    async def is_opted_out(self, *args):
        return self.opted_out


class FakeIncoming:
    def __init__(self, source=None):
        self.source = source

    async def get_by_message_id(self, *args):
        return self.source


class FakeMessaging:
    def __init__(self):
        self.sent = []

    async def send_text(self, recipient, text):
        self.sent.append((recipient, text))
        return "wamid-synthetic-accepted"


class RaisingMessaging:
    def __init__(self, error):
        self.error = error

    async def send_text(self, recipient, text):
        raise self.error


class FakeIdentification:
    def __init__(self, result=None):
        self.result = result or StudentIdentificationResult(status="unknown_student")

    async def identify(self, message):
        return self.result


def outgoing_message(**overrides):
    values = {
        "source_incoming_message_id": "wamid-source-test",
        "business_account_id": "business-test",
        "receiving_phone_number_id": "phone-id-test",
        "recipient_identity_kind": "phone_number",
        "recipient_identity_key": "+15550000001",
        "normalized_destination": "+15550000001",
        "reply_content": "Synthetic reply",
        "service_window_started_at": datetime.now(timezone.utc) - timedelta(minutes=1),
        "claim_token": "claim-test",
        "attempt_count": 1,
        "processing_status": "processing",
        "lease_expires_at": datetime.now(timezone.utc) + timedelta(minutes=1),
    }
    values.update(overrides)
    return WhatsAppOutgoingMessage(**values)


def service_for(message, config, source=None):
    outgoing = FakeOutgoingRepository(message)
    messaging = FakeMessaging()
    service = WhatsAppOutgoingMessageService(
        outgoing,
        FakePreferences(),
        FakeIncoming(source if source is not None else source_for(message)),
        messaging,
        FakeIdentification(),
        config=config,
    )
    return service, outgoing, messaging


def source_for(message, **overrides):
    values = {
        "whatsapp_message_id": message.source_incoming_message_id,
        "business_account_id": message.business_account_id,
        "receiving_phone_number_id": message.receiving_phone_number_id,
        "sender_phone_number": message.normalized_destination,
        "message_type": "text",
        "text_content": "synthetic source body",
        "original_message_timestamp": message.service_window_started_at,
        "source_authenticated": True,
        "synthetic_source": False,
    }
    values.update(overrides)
    return StoredWhatsAppIncomingMessage(**values)


class UniqueMemoryCollection:
    def __init__(self):
        self.document = None

    async def create_index(self, *args, **kwargs):
        return kwargs.get("name", "synthetic-index")

    async def insert_one(self, document):
        if self.document is not None:
            from pymongo.errors import DuplicateKeyError

            raise DuplicateKeyError("synthetic duplicate")
        self.document = dict(document)

    async def find_one(self, query):
        if self.document and all(self.document.get(key) == value for key, value in query.items()):
            return dict(self.document)
        return None


class OutgoingMemoryDatabase:
    def __init__(self):
        self.collections = {}

    def __getitem__(self, name):
        return self.collections.setdefault(name, UniqueMemoryCollection())


class StatusCursor:
    def __init__(self, documents):
        self.documents = documents

    async def to_list(self, length):
        return [dict(item) for item in self.documents[:length]]

    def sort(self, *args, **kwargs):
        return self

    def limit(self, *args, **kwargs):
        return self


class StatusMemoryCollection:
    def __init__(self):
        self.documents = []

    async def create_index(self, *args, **kwargs):
        return kwargs.get("name", "synthetic-index")

    async def insert_one(self, document):
        self.documents.append(dict(document))

    def find(self, query):
        return StatusCursor([doc for doc in self.documents if self._matches(doc, query)])

    async def find_one(self, query):
        return next((dict(doc) for doc in self.documents if self._matches(doc, query)), None)

    async def update_one(self, query, update):
        for document in self.documents:
            if self._matches(document, query):
                document.update(update.get("$set", {}))
                for key in update.get("$unset", {}):
                    document.pop(key, None)
                return type("UpdateResult", (), {"modified_count": 1})()
        return type("UpdateResult", (), {"modified_count": 0})()

    @classmethod
    def _matches(cls, document, query):
        for key, expected in query.items():
            if key == "$or":
                if not any(cls._matches(document, clause) for clause in expected):
                    return False
                continue
            actual = document.get(key)
            if isinstance(expected, dict):
                if "$exists" in expected and ((key in document) != expected["$exists"]):
                    return False
                if "$lt" in expected and (actual is None or not actual < expected["$lt"]):
                    return False
                if "$gt" in expected and (actual is None or not actual > expected["$gt"]):
                    return False
                if "$ne" in expected and actual == expected["$ne"]:
                    return False
            elif actual != expected:
                return False
        return True


class StatusMemoryDatabase:
    def __init__(self):
        self.collections = {}

    def __getitem__(self, name):
        return self.collections.setdefault(name, StatusMemoryCollection())


@pytest.mark.anyio
async def test_live_dispatch_is_disabled_by_default_and_does_not_send():
    service, outgoing, messaging = service_for(
        outgoing_message(),
        Settings(
            _env_file=None,
            whatsapp_business_account_id="business-test",
            whatsapp_phone_number_id="phone-id-test",
        ),
    )
    assert await service.process_one()
    assert messaging.sent == []
    assert outgoing.terminal == ("suppressed", "automatic_replies_disabled")


@pytest.mark.anyio
async def test_outbox_creation_is_idempotent_for_scoped_source_message():
    database = OutgoingMemoryDatabase()
    repository = WhatsAppOutgoingMessageRepository(database)
    message = outgoing_message(synthetic_source=True)
    created, was_created = await repository.create_pending(message)
    duplicate, duplicate_created = await repository.create_pending(
        message.model_copy(
            update={
                "reply_content": "A replay must not replace this",
                "synthetic_source": False,
            }
        )
    )
    assert was_created is True
    assert duplicate_created is False
    assert duplicate.outgoing_message_id == created.outgoing_message_id
    assert duplicate.reply_content == "Synthetic reply"
    assert duplicate.synthetic_source is True


@pytest.mark.anyio
async def test_delivery_statuses_before_acceptance_are_correlated_and_old_events_do_not_regress_state():
    database = StatusMemoryDatabase()
    repository = WhatsAppOutgoingMessageRepository(database)
    outgoing = outgoing_message()
    document = outgoing.model_dump(mode="python")
    document.update({
        "processing_status": "processing",
        "claim_token": "claim-test",
        "lease_expires_at": datetime.now(timezone.utc) + timedelta(minutes=1),
    })
    await database["whatsapp_outgoing_messages"].insert_one(document)
    base = datetime.now(timezone.utc)

    assert not await repository.record_delivery_status(
        business_account_id="business-test",
        receiving_phone_number_id="phone-id-test",
        meta_message_id="wamid-meta-test",
        status="read",
        status_at=base + timedelta(seconds=3),
    )
    assert not await repository.record_delivery_status(
        business_account_id="business-test",
        receiving_phone_number_id="phone-id-test",
        meta_message_id="wamid-meta-test",
        status="sent",
        status_at=base,
    )
    assert await repository.mark_accepted(
        outgoing.outgoing_message_id, "claim-test", "wamid-meta-test"
    )
    saved = await repository.find_by_meta_message_id(
        "business-test", "phone-id-test", "wamid-meta-test"
    )
    assert saved.delivery_status == "read"

    await repository.record_delivery_status(
        business_account_id="business-test",
        receiving_phone_number_id="phone-id-test",
        meta_message_id="wamid-meta-test",
        status="sent",
        status_at=base + timedelta(seconds=1),
    )
    saved = await repository.find_by_meta_message_id(
        "business-test", "phone-id-test", "wamid-meta-test"
    )
    assert saved.delivery_status == "read"


@pytest.mark.anyio
async def test_status_application_recovers_after_acceptance_persistence_crash_window():
    database = StatusMemoryDatabase()
    message = outgoing_message()
    document = message.model_dump(mode="python")
    document.update({
        "processing_status": "processing",
        "claim_token": "claim-test",
        "lease_expires_at": datetime.now(timezone.utc) + timedelta(minutes=1),
    })
    await database["whatsapp_outgoing_messages"].insert_one(document)
    repository = WhatsAppOutgoingMessageRepository(database)
    await repository.record_delivery_status(
        business_account_id="business-test",
        receiving_phone_number_id="phone-id-test",
        meta_message_id="wamid-meta-recovery",
        status="delivered",
        status_at=datetime.now(timezone.utc),
    )

    class CrashAfterAcceptanceRepository(WhatsAppOutgoingMessageRepository):
        async def _apply_pending_status_events(self, **kwargs):
            raise RuntimeError("synthetic interruption after acceptance write")

    interrupted = CrashAfterAcceptanceRepository(database)
    with pytest.raises(RuntimeError, match="synthetic interruption"):
        await interrupted.mark_accepted(
            message.outgoing_message_id, "claim-test", "wamid-meta-recovery"
        )
    assert await repository.reconcile_pending_delivery_status_events() == 1
    saved = await repository.find_by_meta_message_id(
        "business-test", "phone-id-test", "wamid-meta-recovery"
    )
    assert saved.delivery_status == "delivered"

@pytest.mark.anyio
async def test_dispatch_requires_live_flags_allowlist_and_open_service_window():
    config = enabled_live_config()
    service, outgoing, messaging = service_for(outgoing_message(), config)
    assert await service.process_one()
    assert messaging.sent == [("15550000001", "Synthetic reply")]
    assert outgoing.accepted == "wamid-synthetic-accepted"

    expired_service, expired_outgoing, expired_messaging = service_for(
        outgoing_message(service_window_started_at=datetime.now(timezone.utc) - timedelta(hours=25)), config
    )
    await expired_service.process_one()
    assert expired_messaging.sent == []
    assert expired_outgoing.terminal == ("suppressed", "service_window_expired")


@pytest.mark.anyio
async def test_dispatch_without_allowlisted_recipient_is_suppressed():
    with pytest.raises(ValidationError, match="recipient allowlist"):
        enabled_live_config(allowlist="")


@pytest.mark.anyio
@pytest.mark.parametrize(
    ("source_overrides", "reason"),
    [
        ({"source_authenticated": False}, "source_not_authenticated"),
        ({"synthetic_source": True}, "synthetic_source"),
        ({"sender_phone_number": "+15550000002"}, "source_provenance_mismatch"),
        ({"business_account_id": "other-business"}, "source_provenance_mismatch"),
    ],
)
async def test_live_dispatch_requires_fresh_authenticated_scoped_source(source_overrides, reason):
    message = outgoing_message()
    source = source_for(message, **source_overrides)
    service, outgoing, messaging = service_for(message, enabled_live_config(), source)
    await service.process_one()
    assert messaging.sent == []
    assert outgoing.terminal == ("suppressed", reason)


@pytest.mark.anyio
async def test_live_dispatch_requires_explicit_database_and_operator_confirmation():
    with pytest.raises(ValidationError, match="database name"):
        enabled_live_config(mongodb_db_name="test_database")
    with pytest.raises(ValidationError, match="operator confirmation"):
        enabled_live_config(whatsapp_live_delivery_operator_confirmed=False)


@pytest.mark.anyio
async def test_synthetic_local_message_cannot_establish_live_send_eligibility():
    config = enabled_live_config()
    service, outgoing, messaging = service_for(outgoing_message(synthetic_source=True), config)
    await service.process_one()
    assert messaging.sent == []
    assert outgoing.terminal == ("suppressed", "synthetic_source")


def test_test_and_live_delivery_configuration_cannot_be_mixed():
    with pytest.raises(ValidationError):
        Settings(_env_file=None, whatsapp_live_outgoing_delivery_enabled=True)
    with pytest.raises(ValidationError):
        Settings(_env_file=None, whatsapp_runtime_environment="live")


def enabled_live_config(*, allowlist="15550000001", **overrides):
    values = {
        "_env_file": None,
        "whatsapp_runtime_environment": "live",
        "mongodb_uri": "mongodb+srv://live.example.invalid/studypilot_live",
        "mongodb_db_name": "studypilot_live",
        "whatsapp_live_database_name": "studypilot_live",
        "whatsapp_access_token": "synthetic-live-token",
        "whatsapp_phone_number_id": "phone-id-test",
        "whatsapp_business_account_id": "business-test",
        "whatsapp_api_version": "v99.0",
        "whatsapp_automatic_replies_enabled": True,
        "whatsapp_live_outgoing_delivery_enabled": True,
        "whatsapp_outgoing_test_mode": False,
        "whatsapp_live_delivery_operator_confirmed": True,
        "whatsapp_outgoing_recipient_allowlist": allowlist,
    }
    values.update(overrides)
    return Settings(
        **values,
    )


@pytest.mark.anyio
async def test_opted_out_recipient_is_suppressed():
    message = outgoing_message()
    outgoing = FakeOutgoingRepository(message)
    messaging = FakeMessaging()
    service = WhatsAppOutgoingMessageService(
        outgoing, FakePreferences(opted_out=True), FakeIncoming(source_for(message)), messaging, FakeIdentification(),
        config=enabled_live_config(),
    )
    await service.process_one()
    assert messaging.sent == []
    assert outgoing.terminal == ("suppressed", "recipient_opted_out")


@pytest.mark.anyio
async def test_rate_limit_is_scheduled_for_bounded_retry():
    message = outgoing_message()
    outgoing = FakeOutgoingRepository(message)
    service = WhatsAppOutgoingMessageService(
        outgoing,
        FakePreferences(),
        FakeIncoming(source_for(message)),
        RaisingMessaging(WhatsAppRateLimitError(
            "synthetic rate limit", http_status=429, meta_error_code=4, meta_error_subcode=1200,
        )),
        FakeIdentification(),
        config=enabled_live_config(),
    )
    await service.process_one()
    assert outgoing.retry is not None
    assert outgoing.retry["error_code"] == "rate_limited"
    assert outgoing.retry["http_status"] == 429
    assert outgoing.retry["meta_error_code"] == 4
    assert outgoing.retry["meta_error_subcode"] == 1200
    assert outgoing.terminal is None


@pytest.mark.anyio
@pytest.mark.parametrize(
    "error",
    [
        WhatsAppAuthenticationError("safe", http_status=401, meta_error_code=190, meta_error_subcode=463),
        WhatsAppPermissionError("safe", http_status=403, meta_error_code=200, meta_error_subcode=10),
        WhatsAppInvalidRecipientError("safe", http_status=400, meta_error_code=131030, meta_error_subcode=2494010),
        WhatsAppAPIError("safe", http_status=400, meta_error_code=999, meta_error_subcode=17),
    ],
)
async def test_rejected_api_diagnostics_are_logged_and_persisted_without_message_data(error, caplog):
    message = outgoing_message(reply_content="private student text")
    outgoing = FakeOutgoingRepository(message)
    service = WhatsAppOutgoingMessageService(
        outgoing, FakePreferences(), FakeIncoming(source_for(message)), RaisingMessaging(error), FakeIdentification(),
        config=enabled_live_config(),
    )

    assert await service.process_one()
    assert outgoing.terminal == ("failed", "meta_request_rejected")
    assert outgoing.terminal_details == {
        "now": outgoing.terminal_details["now"],
        "http_status": error.http_status,
        "meta_error_code": error.meta_error_code,
        "meta_error_subcode": error.meta_error_subcode,
    }
    assert f"http_status={error.http_status}" in caplog.text
    assert f"meta_error_code={error.meta_error_code}" in caplog.text
    assert f"meta_error_subcode={error.meta_error_subcode}" in caplog.text
    assert "private student text" not in caplog.text
    assert "15550000001" not in caplog.text


@pytest.mark.anyio
async def test_repository_persists_only_bounded_numeric_provider_diagnostics():
    database = StatusMemoryDatabase()
    repository = WhatsAppOutgoingMessageRepository(database)
    message = outgoing_message()
    document = message.model_dump(mode="python")
    await database["whatsapp_outgoing_messages"].insert_one(document)

    assert await repository.mark_terminal(
        message.outgoing_message_id, "claim-test", "failed", "meta_request_rejected",
        http_status=403, meta_error_code=200, meta_error_subcode=10,
    )
    saved = await database["whatsapp_outgoing_messages"].find_one({"outgoing_message_id": message.outgoing_message_id})
    assert saved["sanitized_http_status"] == 403
    assert saved["sanitized_meta_error_code"] == 200
    assert saved["sanitized_meta_error_subcode"] == 10
    assert "phone" not in str(saved.get("sanitized_error_code"))


@pytest.mark.anyio
async def test_specific_diagnostic_dispatch_claims_only_one_never_attempted_help_reply():
    message = outgoing_message(
        processing_status="pending", attempt_count=0, claim_token=None, lease_expires_at=None,
        dispatched_at=None, reply_content="Generic HELP response",
    )
    outgoing = FakeOutgoingRepository(message)
    service = WhatsAppOutgoingMessageService(
        outgoing, FakePreferences(), FakeIncoming(source_for(message, text_content="HELP")),
        FakeMessaging(), FakeIdentification(), config=enabled_live_config(),
    )

    assert await service.process_fresh_pending_message(message.outgoing_message_id)
    assert outgoing.specific_claim_ids == [message.outgoing_message_id]
    assert outgoing.maintenance_calls == 0
    assert outgoing.accepted == "wamid-synthetic-accepted"


@pytest.mark.anyio
async def test_specific_diagnostic_dispatch_refuses_previously_attempted_record():
    message = outgoing_message(processing_status="pending", attempt_count=1, claim_token=None, lease_expires_at=None)
    outgoing = FakeOutgoingRepository(message)
    service = WhatsAppOutgoingMessageService(
        outgoing, FakePreferences(), FakeIncoming(source_for(message, text_content="HELP")),
        FakeMessaging(), FakeIdentification(), config=enabled_live_config(),
    )

    assert not await service.process_fresh_pending_message(message.outgoing_message_id)
    assert outgoing.accepted is None
    assert outgoing.maintenance_calls == 0


@pytest.mark.anyio
@pytest.mark.parametrize(
    ("error", "expected_status"),
    [
        (WhatsAppAuthenticationError("synthetic auth failure"), "failed"),
        (WhatsAppRequestTimeoutError("synthetic timeout"), "delivery_uncertain"),
    ],
)
async def test_authentication_and_ambiguous_failures_are_never_retried(error, expected_status):
    message = outgoing_message()
    outgoing = FakeOutgoingRepository(message)
    service = WhatsAppOutgoingMessageService(
        outgoing,
        FakePreferences(),
        FakeIncoming(source_for(message)),
        RaisingMessaging(error),
        FakeIdentification(),
        config=enabled_live_config(),
    )
    await service.process_one()
    assert outgoing.terminal[0] == expected_status
    assert outgoing.retry is None


@pytest.mark.anyio
async def test_registration_reply_is_recovered_before_unverified_profile_gate():
    original_reply = "Your profile has been created. Registration is complete."
    incoming = StoredWhatsAppIncomingMessage(
        whatsapp_message_id="wamid-confirm-test",
        business_account_id="business-test",
        receiving_phone_number_id="phone-id-test",
        sender_phone_number="+15550000001",
        message_type="text",
        text_content="CONFIRM",
        original_message_timestamp=datetime.now(timezone.utc),
    )

    class Conversations:
        async def find_for_message(self, *args, **kwargs):
            return type(
                "Conversation",
                (),
                {
                    "conversation_id": "conversation-test",
                    "last_processed_message_timestamp": None,
                    "processed_message_ids": ["wamid-confirm-test"],
                },
            )()

        @staticmethod
        def processed_result_for_message(conversation, message_id):
            class SavedResult:
                reply_text = original_reply

            return SavedResult()

    class Registration:
        async def process_message(self, *args):
            raise AssertionError("replay must reuse the stored registration result")

    identification = FakeIdentification(
        StudentIdentificationResult(
            status="existing_student_profile_match", matched_student_id="student-test"
        )
    )
    outgoing = FakeOutgoingRepository(outgoing_message())
    router = WhatsAppMessageRouterService(
        identification,
        Registration(),
        Conversations(),
        outgoing,
        FakePreferences(),
        config=Settings(
            _env_file=None,
            whatsapp_business_account_id="business-test",
            whatsapp_phone_number_id="phone-id-test",
            whatsapp_automatic_replies_enabled=True,
        ),
    )
    routed = await router.route_message(incoming)
    assert routed.routing_result.outcome == "reply"
    assert outgoing.created[0].reply_content == original_reply


@pytest.mark.anyio
async def test_incoming_worker_uses_and_releases_per_identity_processing_scope():
    incoming = StoredWhatsAppIncomingMessage(
        whatsapp_message_id="wamid-sequenced-test",
        business_account_id="business-test",
        receiving_phone_number_id="phone-id-test",
        sender_phone_number="+15550000001",
        message_type="text",
        text_content="HELP",
        source_authenticated=True,
    )

    class Repository:
        released = False
        completed = None

        async def recover_expired_leases(self, **kwargs):
            return 0

        async def claim_next_sequential(self, *args, **kwargs):
            document = incoming.model_dump(mode="python")
            document.update({
                "processing_status": "processing",
                "claim_token": "claim-sequence-test",
                "processing_lease_expires_at": datetime.now(timezone.utc) + timedelta(minutes=1),
            })
            return {"claimed_message": document, "scope_key": "scope-test", "scope_lock_token": "lock-test"}

        async def release_scope(self, scope_key, token):
            self.released = (scope_key, token) == ("scope-test", "lock-test")

        async def mark_completed(self, *args, **kwargs):
            self.completed = kwargs
            return True

    class Router:
        async def route_message(self, message):
            from app.schemas.whatsapp_outgoing_message import WhatsAppRoutingResult
            from app.services.whatsapp_message_router_service import RoutedIncomingMessage

            return RoutedIncomingMessage(
                StudentIdentificationResult(status="unknown_student"),
                WhatsAppRoutingResult(
                    source_incoming_message_id=message.whatsapp_message_id,
                    receiving_phone_number_id=message.receiving_phone_number_id,
                    outcome="no_reply",
                    sanitized_reason="test_no_reply",
                ),
            )

    repository = Repository()
    service = WhatsAppMessageProcessingService(
        repository,
        processor=Router(),
        config=Settings(_env_file=None),
    )
    assert await service.process_one()
    assert repository.released is True
    assert repository.completed["routing_status"] == "no_reply"

