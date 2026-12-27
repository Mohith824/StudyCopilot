"""Fail-closed routing integration tests with synthetic identities and providers."""

from datetime import datetime, timezone

import pytest

from app.config import Settings
from app.schemas.ai_agent import AgentIdentityContext, AgentResponse
from app.schemas.ai_agent import AcademicRecord, TaskToolOutput
from app.schemas.whatsapp import StoredWhatsAppIncomingMessage
from app.services.student_identification_service import StudentIdentificationResult
from app.services.whatsapp_message_router_service import WhatsAppMessageRouterService
from app.services.whatsapp_academic_agent_service import WhatsAppAcademicAgentService
from app.services.ai_agent_orchestrator import InMemoryAgentMemoryStore, AgentOrchestrator


BUSINESS = "business-test"
RECEIVER = "phone-id-test"
STUDENT = "student-verified-test"


class FakeIdentification:
    def __init__(self, result):
        self.result = result

    async def identify(self, _message):
        return self.result


class FakeRegistration:
    async def process_message(self, *_args):
        raise AssertionError("verified agent routing must not enter registration")


class FakeConversations:
    async def find_for_message(self, *_args, **_kwargs):
        return None

    @staticmethod
    def processed_result_for_message(*_args):
        return None


class FakePreferences:
    def __init__(self):
        self.opted_out = False
        self.calls = []

    async def is_opted_out(self, *_scope):
        return self.opted_out

    async def set_opt_out(self, *_scope):
        opted_out = bool(_scope[-1])
        self.opted_out = opted_out
        self.calls.append(opted_out)


class FakeOutgoing:
    def __init__(self):
        self.messages = []

    async def create_pending(self, message):
        self.messages.append(message)
        return message, True


class FakeAgent:
    def __init__(self):
        self.calls = []

    async def handle(self, text, *, identity, synthetic_input, source_message_id=None, external_data_authorized=False):
        self.calls.append((text, identity, synthetic_input, source_message_id, external_data_authorized))
        return AgentResponse(status="tool_result", message="Recorded result from a validated tool.", tool_status="success")


def setup_router(*, identification, enabled=True, agent=None):
    settings = Settings(
        _env_file=None,
        whatsapp_business_account_id=BUSINESS,
        whatsapp_phone_number_id=RECEIVER,
        whatsapp_automatic_replies_enabled=True,
        whatsapp_agent_enabled=enabled,
    )
    prefs = FakePreferences()
    outgoing = FakeOutgoing()
    router = WhatsAppMessageRouterService(
        identification,
        FakeRegistration(),
        FakeConversations(),
        outgoing,
        prefs,
        agent=agent,
        config=settings,
    )
    return router, prefs, outgoing


def incoming(text="List my tasks", *, message_id="wamid-synthetic-001"):
    return StoredWhatsAppIncomingMessage(
        whatsapp_message_id=message_id,
        business_account_id=BUSINESS,
        receiving_phone_number_id=RECEIVER,
        sender_phone_number="+14155550123",
        business_scoped_user_id="scoped-user-synthetic",
        message_type="text",
        text_content=text,
        original_message_timestamp=datetime(2026, 12, 1, tzinfo=timezone.utc),
        source_authenticated=True,
        synthetic_source=True,
    )


@pytest.mark.anyio
async def test_verified_identity_is_routed_through_scoped_agent_and_outbox():
    agent = FakeAgent()
    router, _, outgoing = setup_router(
        identification=FakeIdentification(StudentIdentificationResult(
            status="existing_student_profile_match", matched_student_id=STUDENT, linkage_status="verified"
        )),
        agent=agent,
    )

    routed = await router.route_message(incoming())

    assert len(agent.calls) == 1
    text, identity, synthetic_input, source_message_id, external_data_authorized = agent.calls[0]
    assert text == "List my tasks"
    assert identity.verified is True and identity.student_id == STUDENT
    assert identity.scope_key.startswith("whatsapp:")
    assert "14155550123" not in identity.scope_key
    assert synthetic_input is False
    assert source_message_id == "wamid-synthetic-001"
    assert external_data_authorized is False
    assert routed.routing_result.outcome == "reply"
    assert len(outgoing.messages) == 1
    assert outgoing.messages[0].source_incoming_message_id == "wamid-synthetic-001"
    assert outgoing.messages[0].requires_verified_identity is True
    assert outgoing.messages[0].expected_student_id == STUDENT
    assert outgoing.messages[0].synthetic_source is True


@pytest.mark.anyio
async def test_unverified_profile_never_reaches_agent_or_student_data():
    agent = FakeAgent()
    router, _, outgoing = setup_router(
        identification=FakeIdentification(StudentIdentificationResult(
            status="existing_student_profile_match", matched_student_id=STUDENT, linkage_status="unverified"
        )),
        agent=agent,
    )

    routed = await router.route_message(incoming())

    assert agent.calls == []
    assert "can't access an existing account" in outgoing.messages[0].reply_content
    assert outgoing.messages[0].requires_verified_identity is False
    assert routed.routing_result.outcome == "reply"


@pytest.mark.anyio
async def test_agent_feature_gate_defaults_closed_even_with_agent_object():
    agent = FakeAgent()
    router, _, outgoing = setup_router(
        identification=FakeIdentification(StudentIdentificationResult(
            status="existing_student_profile_match", matched_student_id=STUDENT, linkage_status="verified"
        )),
        enabled=False,
        agent=agent,
    )

    await router.route_message(incoming())

    assert agent.calls == []
    assert "Study management features are coming soon" in outgoing.messages[0].reply_content


@pytest.mark.anyio
async def test_stop_precedes_agent_and_updates_opt_out():
    agent = FakeAgent()
    router, prefs, outgoing = setup_router(
        identification=FakeIdentification(StudentIdentificationResult(
            status="existing_student_profile_match", matched_student_id=STUDENT, linkage_status="verified"
        )),
        agent=agent,
    )

    routed = await router.route_message(incoming("STOP"))

    assert prefs.opted_out is True
    assert prefs.calls == [True]
    assert agent.calls == []
    assert outgoing.messages == []
    assert routed.routing_result.outcome == "no_reply"


@pytest.mark.anyio
async def test_opted_out_recipient_never_reaches_agent():
    agent = FakeAgent()
    router, prefs, outgoing = setup_router(
        identification=FakeIdentification(StudentIdentificationResult(
            status="existing_student_profile_match", matched_student_id=STUDENT, linkage_status="verified"
        )),
        agent=agent,
    )
    prefs.opted_out = True

    routed = await router.route_message(incoming())

    assert agent.calls == []
    assert outgoing.messages == []
    assert routed.routing_result.sanitized_reason == "recipient_opted_out"


@pytest.mark.anyio
async def test_agent_failure_uses_sanitized_reply_and_real_incoming_id():
    class BrokenAgent:
        async def handle(self, *_args, **_kwargs):
            return AgentResponse(status="unavailable", message="Intent classification is temporarily unavailable.")

    router, _, outgoing = setup_router(
        identification=FakeIdentification(StudentIdentificationResult(
            status="existing_student_profile_match", matched_student_id=STUDENT, linkage_status="verified"
        )),
        agent=BrokenAgent(),
    )

    await router.route_message(incoming(message_id="wamid-real-source-synthetic-fixture"))

    assert outgoing.messages[0].source_incoming_message_id == "wamid-real-source-synthetic-fixture"
    assert outgoing.messages[0].reply_content == "Intent classification is temporarily unavailable."


@pytest.mark.anyio
async def test_agent_persistence_failure_propagates_for_worker_retry_without_queuing_reply():
    class BrokenAgent:
        async def handle(self, *_args, **_kwargs):
            raise RuntimeError("synthetic persistence failure")

    router, _, outgoing = setup_router(
        identification=FakeIdentification(StudentIdentificationResult(
            status="existing_student_profile_match", matched_student_id=STUDENT, linkage_status="verified"
        )),
        agent=BrokenAgent(),
    )

    with pytest.raises(RuntimeError, match="synthetic persistence failure"):
        await router.route_message(incoming())

    assert outgoing.messages == []


@pytest.mark.anyio
async def test_deterministic_task_list_uses_validated_tool_without_classifier():
    class Dispatcher:
        def __init__(self):
            self.calls = []

        async def dispatch(self, name, arguments, *, execution_context):
            self.calls.append((name, arguments, execution_context))
            return type("Result", (), {"output": TaskToolOutput(
                status="success", message="Found 1 task(s).",
                items=[AcademicRecord(reference="safe-ref", title="Read chapter", subject="Math", status="pending")],
            )})()

    class Agent:
        def __init__(self):
            self.dispatcher = Dispatcher()
            self.handle_calls = []

        async def handle(self, *args, **kwargs):
            self.handle_calls.append((args, kwargs))
            raise AssertionError("deterministic reads must not invoke a classifier")

    agent = Agent()
    service = WhatsAppAcademicAgentService(agent)
    identity = AgentIdentityContext(scope_key="synthetic-scope", verified=True, student_id=STUDENT)

    result = await service.handle("show tasks", identity=identity)

    assert result.status == "tool_result"
    assert "Read chapter" in result.message
    assert agent.handle_calls == []
    assert agent.dispatcher.calls[0][2].student_id == STUDENT
    assert agent.dispatcher.calls[0][2].verified is True


@pytest.mark.anyio
async def test_memory_delete_control_is_owner_scoped_and_explicit():
    class Memory:
        def __init__(self):
            self.deleted = []
            self.maximum_entries = 100

        async def delete(self, student_id, memory_id):
            self.deleted.append((student_id, memory_id))
            return True

    class Agent:
        memory_store = InMemoryAgentMemoryStore()
        _memory_key = staticmethod(AgentOrchestrator._memory_key)

        async def handle(self, *_args, **_kwargs):
            raise AssertionError("memory control should be deterministic")

    memory = Memory()
    service = WhatsAppAcademicAgentService(Agent(), memory)
    identity = AgentIdentityContext(scope_key="scope", verified=True, student_id=STUDENT)

    result = await service.handle(
        "MEMORY DELETE memory-synthetic-1", identity=identity, source_message_id="wamid-memory-delete-1",
    )
    replay = await service.handle(
        "MEMORY DELETE memory-synthetic-1", identity=identity, source_message_id="wamid-memory-delete-1",
    )

    assert result.tool_status == "success"
    assert replay == result
    assert memory.deleted == [(STUDENT, "memory-synthetic-1")]


@pytest.mark.anyio
async def test_recommendation_acceptance_is_owner_scoped_and_does_not_complete_work():
    class FeedbackRepository:
        async def get(self, student_id, recommendation_id):
            assert student_id == STUDENT
            assert recommendation_id == "recommendation-synthetic-1"
            return None

    class Recommendations:
        feedback_repository = FeedbackRepository()

        def __init__(self):
            self.calls = []

        async def feedback(self, identity, value):
            self.calls.append((identity.student_id, value))
            return object()

    class Agent:
        def __init__(self):
            self.recommendation_service = Recommendations()

        async def handle(self, *_args, **_kwargs):
            raise AssertionError("feedback controls do not require a model")

    agent = Agent()
    service = WhatsAppAcademicAgentService(agent)
    identity = AgentIdentityContext(scope_key="scope", verified=True, student_id=STUDENT)

    result = await service.handle(
        "RECOMMENDATION recommendation-synthetic-1 ACCEPT", identity=identity,
    )

    assert result.tool_status == "success"
    assert "No academic task was marked complete" in result.message
    assert agent.recommendation_service.calls[0][0] == STUDENT
    assert agent.recommendation_service.calls[0][1].action == "accepted"


@pytest.mark.anyio
async def test_unverified_identity_cannot_view_memory_or_recommendations():
    class Memory:
        async def retrieve(self, *_args, **_kwargs):
            raise AssertionError("unverified student data must not be read")

    class Agent:
        async def handle(self, *_args, **_kwargs):
            raise AssertionError("unverified identity must not reach the agent")

    service = WhatsAppAcademicAgentService(Agent(), Memory())
    identity = AgentIdentityContext(scope_key="scope", verified=False)

    result = await service.handle("MEMORY VIEW", identity=identity)

    assert result.status == "unauthorized"


@pytest.mark.anyio
async def test_mutation_confirmation_reply_contains_validated_exact_arguments():
    class Agent:
        async def handle(self, *_args, **_kwargs):
            return AgentResponse(
                status="confirmation_required",
                message="Review the exact operation arguments below, then send CONFIRM before the operation expires.",
                confirmation_arguments={"title": "Read chapter", "due_date": "2026-12-30"},
                confirmation_id="confirmation-synthetic-1",
            )

    service = WhatsAppAcademicAgentService(Agent())
    identity = AgentIdentityContext(scope_key="scope", verified=True, student_id=STUDENT)

    response = await service.handle("Add a task", identity=identity)

    assert response.status == "confirmation_required"
    assert "title: Read chapter" in response.message
    assert "due date: 2026-12-30" in response.message
    assert "reply CONFIRM" in response.message


@pytest.mark.anyio
async def test_agent_task_list_is_formatted_from_validated_tool_output():
    class Agent:
        async def handle(self, *_args, **_kwargs):
            return AgentResponse(
                status="tool_result", tool_name="list_tasks", message="Found 1 task(s).",
                tool_status="success", result_data={
                    "status": "success", "message": "Found 1 task(s).", "items": [
                        {"reference": "safe-ref", "title": "Read chapter", "subject": "Math",
                         "due_date": "2026-12-30", "status": "pending"}
                    ]
                },
            )

    service = WhatsAppAcademicAgentService(Agent())
    identity = AgentIdentityContext(scope_key="scope", verified=True, student_id=STUDENT)

    response = await service.handle("List my tasks", identity=identity)

    assert "Read chapter" in response.message
    assert "Math" in response.message
    assert "2026-12-30" in response.message
