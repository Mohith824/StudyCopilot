"""Fail-closed routing integration tests with synthetic identities and providers."""

from datetime import date, datetime, timezone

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
async def test_end_to_end_whatsapp_natural_confirmation_and_cancellation_use_pending_operation_handler():
    from app.ai.tool_registry import ToolDefinition, ToolDispatcher, ToolRegistry
    from app.schemas.ai_agent import AssignmentCreateArgs, AssignmentToolOutput, StudentAgentContext
    from app.schemas.ai_intent import AcademicEntities, AcademicIntent, AcademicIntentResult
    from app.services.ai_agent_orchestrator import AgentOrchestrator, InMemoryAgentMemoryStore

    class Classifier:
        result = AcademicIntentResult(
            intent=AcademicIntent.ADD_ASSIGNMENT,
            entities=AcademicEntities(assignment_title="AI coursework", subject="AI"),
        )
        async def classify(self, *_args, **_kwargs): return self.result

    class Context:
        async def get_context(self, student_id):
            return StudentAgentContext(student_id=student_id, subjects=["Artificial Intelligence"], timezone="Asia/Kolkata")

    calls = []
    async def add_assignment(args, _security):
        calls.append(args.title)
        return AssignmentToolOutput(status="success", message="Assignment saved.")

    registry = ToolRegistry()
    registry.register(ToolDefinition("add_assignment", AssignmentCreateArgs, AssignmentToolOutput,
        handler=add_assignment, mutating=True, mock_tool=True))
    agent = AgentOrchestrator(Classifier(), ToolDispatcher(registry), context_provider=Context(),
                              memory_store=InMemoryAgentMemoryStore())
    adapter = WhatsAppAcademicAgentService(agent)
    router, _prefs, outgoing = setup_router(
        identification=FakeIdentification(StudentIdentificationResult(
            status="existing_student_profile_match", matched_student_id=STUDENT, linkage_status="verified")),
        agent=adapter,
    )

    confirmations = ("Go ahead", "Yes, go ahead", "Yes, save it", "Go ahead and save it")
    for index, phrase in enumerate(confirmations):
        preview = await router.route_message(incoming("Add my AI coursework", message_id=f"wamid-preview-{index}"))
        assert preview.routing_result.outcome == "reply"
        assert "Here's the assignment I'm about to add:" in outgoing.messages[-1].reply_content
        assert len(calls) == index
        confirmed = await router.route_message(incoming(phrase, message_id=f"wamid-confirm-{index}"))
        assert confirmed.routing_result.outcome == "reply"
        assert len(calls) == index + 1, f"phrase {phrase!r} did not reach the pending operation handler"
        assert "Assignment saved." in outgoing.messages[-1].reply_content
        assert len(calls) == index + 1

    for index, phrase in enumerate(("No, cancel that", "Actually, never mind")):
        await router.route_message(incoming("Add my AI coursework", message_id=f"wamid-cancel-preview-{index}"))
        cancelled = await router.route_message(incoming(phrase, message_id=f"wamid-cancel-{index}"))
        assert cancelled.routing_result.outcome == "reply"
        assert "cancelled" in outgoing.messages[-1].reply_content.casefold()
        assert len(calls) == len(confirmations)

    # With no pending operation, a phrase is still routed to the existing
    # confirmation handler, which safely declines it without running a tool.
    await router.route_message(incoming("Go ahead", message_id="wamid-no-pending-confirm"))
    assert len(calls) == len(confirmations)
    assert "nothing waiting" in outgoing.messages[-1].reply_content.casefold()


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
    assert "academic assistant isn't available right now" in outgoing.messages[0].reply_content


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
    assert "Title: Read chapter" in response.message
    assert "Due: 30 December 2026" in response.message
    assert "go ahead" in response.message


@pytest.mark.anyio
async def test_agent_task_list_is_formatted_from_validated_tool_output():
    class Agent:
        async def handle(self, *_args, **_kwargs):
            return AgentResponse(
                status="tool_result", tool_name="list_tasks", message="Found 1 task(s).",
                tool_status="success", result_data={
                    "status": "success", "message": "Found 1 task(s).", "items": [
                        {"reference": "safe-ref", "title": "Read chapter", "subject": "Math",
                         "due_date": "2026-12-30", "status": "pending", "estimated_study_minutes": 120,
                         "priority": "high"}
                    ]
                },
            )

    service = WhatsAppAcademicAgentService(Agent())
    identity = AgentIdentityContext(scope_key="scope", verified=True, student_id=STUDENT)

    response = await service.handle("List my tasks", identity=identity)

    assert "Read chapter" in response.message
    assert "Math" in response.message
    assert "30 December 2026" in response.message
    assert "about 2 hours" in response.message
    assert "High priority" in response.message


@pytest.mark.anyio
async def test_natural_recommendation_dismissal_uses_one_unambiguous_scoped_recommendation():
    from datetime import datetime, timezone
    from app.schemas.adaptive_learning import AcademicRecommendation, RecommendationEvidence
    from app.services.ai_agent_orchestrator import AgentOrchestrator, InMemoryAgentMemoryStore

    recommendation = AcademicRecommendation(
        recommendation_id="internal-rec-id-1", recommendation_type="urgent_assignment",
        suggested_action="Start the Computer Vision report before its deadline.",
        explanation="A recorded deadline is approaching.",
        evidence=[RecommendationEvidence(source_type="academic_record", reference="record-1", detail="Synthetic evidence")],
        generated_at=datetime.now(timezone.utc), urgency_score=80, relevance_score=80, evidence_score=80,
    )

    class FeedbackRepository:
        async def get(self, *_args):
            return None

    class RecommendationService:
        feedback_repository = FeedbackRepository()
        def __init__(self): self.saved = []; self.rows = [recommendation]
        async def generate(self, *_args, **_kwargs): return self.rows
        async def feedback(self, identity, value): self.saved.append((identity.student_id, value.action, value.recommendation_id))

    class Agent:
        recommendation_service = RecommendationService()
        memory_store = InMemoryAgentMemoryStore()
        _memory_key = staticmethod(AgentOrchestrator._memory_key)
        async def handle(self, *_args, **_kwargs): raise AssertionError("natural recommendation feedback is local")

    agent = Agent()
    response = await WhatsAppAcademicAgentService(agent).handle(
        "I don't want to follow that recommendation.",
        identity=AgentIdentityContext(scope_key="scope", verified=True, student_id=STUDENT),
    )
    assert response.tool_status == "success"
    assert "dismissed" in response.message.casefold()
    assert "internal-rec-id-1" not in response.message
    assert agent.recommendation_service.saved == [(STUDENT, "dismissed", "internal-rec-id-1")]
    agent.recommendation_service.rows = [recommendation, recommendation.model_copy(update={
        "recommendation_id": "internal-rec-id-2", "suggested_action": "Review the upcoming exam topics."
    })]
    ambiguous = await WhatsAppAcademicAgentService(agent).handle(
        "I don't want to follow that recommendation.",
        identity=AgentIdentityContext(scope_key="scope", verified=True, student_id=STUDENT),
    )
    assert ambiguous.status == "clarification"
    assert "Which one" in ambiguous.message
    assert len(agent.recommendation_service.saved) == 1
    selected = await WhatsAppAcademicAgentService(agent).handle(
        "the second one",
        identity=AgentIdentityContext(scope_key="scope", verified=True, student_id=STUDENT),
    )
    assert selected.tool_status == "success"
    assert agent.recommendation_service.saved[-1] == (STUDENT, "dismissed", "internal-rec-id-2")


@pytest.mark.anyio
async def test_natural_today_work_question_uses_student_local_date_and_read_only_tools():
    from types import SimpleNamespace
    from app.schemas.ai_agent import AcademicRecord, StudentAgentContext, TaskToolOutput

    class Dispatcher:
        def __init__(self): self.calls = []
        async def dispatch(self, name, arguments, **_kwargs):
            self.calls.append((name, arguments))
            rows = [] if name == "view_assignments" else [AcademicRecord(
                reference="Lab report", title="Lab report", subject="Computer Vision",
                due_date=date(2035, 2, 2), status="pending", estimated_study_minutes=90,
            )]
            return SimpleNamespace(output=TaskToolOutput(status="success", message="Loaded.", items=rows))

    class ContextProvider:
        async def get_context(self, student_id):
            return StudentAgentContext(student_id=student_id, timezone="Asia/Kolkata", subjects=["Computer Vision"])

    class Agent:
        dispatcher = Dispatcher()
        context_provider = ContextProvider()
        clock = staticmethod(lambda: datetime(2035, 2, 1, 20, 0, tzinfo=timezone.utc))

    agent = Agent()
    response = await WhatsAppAcademicAgentService(agent).handle(
        "What do I need to finish today?",
        identity=AgentIdentityContext(scope_key="scope", verified=True, student_id=STUDENT),
    )
    assert response.tool_status == "success"
    assert "2 February 2035" in response.message
    assert "Lab report" in response.message and "about 1 hour 30 min" in response.message
    assert [args["due_from"] for _, args in agent.dispatcher.calls] == ["2035-02-02", "2035-02-02"]
