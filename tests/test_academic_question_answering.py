from datetime import datetime, timezone
from types import SimpleNamespace

import pytest
from bson import ObjectId

from app.ai.provider import GeneratedStructured
from app.ai.tool_registry import ToolDispatcher, ToolRegistry
from app.schemas.academic_answer import AcademicAnswer
from app.schemas.ai_agent import AgentIdentityContext, AcademicContextRecord, StudentAgentContext
from app.schemas.ai_intent import AcademicIntent, AcademicIntentResult
from app.services.ai_agent_orchestrator import AgentOrchestrator, InMemoryAgentMemoryStore


STUDENT = str(ObjectId("65a000000000000000000001"))
NOW = datetime(2035, 2, 12, 4, 30, tzinfo=timezone.utc)


class MockAnswerProvider:
    provider_name = "gemini"

    def __init__(self):
        self.prompts = []
        self.instructions = []
        self.fail = False

    async def generate_structured(self, prompt, *, schema, system_instruction=None, max_output_tokens=None):
        self.prompts.append(prompt)
        self.instructions.append(system_instruction)
        if self.fail:
            raise TimeoutError("synthetic timeout")
        assert schema is AcademicAnswer
        return GeneratedStructured(
            value=AcademicAnswer(answer="A convolutional neural network learns visual patterns in layers."),
            provider="gemini", model="mock-gemini",
        )


class Classifier:
    def __init__(self, provider):
        self.provider = provider
        self.config = SimpleNamespace(
            ai_enabled=True,
            whatsapp_agent_external_ai_enabled=True,
            ai_api_client_age_eligible=True,
            ai_external_data_reviewed=True,
            ai_test_mode=False,
            ai_max_output_tokens=512,
            gemini_api_key="SECRET_API_KEY_MUST_NOT_BE_SENT",
        )

    async def classify(self, *_args, **_kwargs):
        return AcademicIntentResult(
            intent=AcademicIntent.ACADEMIC_QUESTION,
            classification_source="ai",
        )


class ContextProvider:
    async def get_context(self, student_id):
        return StudentAgentContext(
            student_id=student_id,
            subjects=["PRIVATE_PROFILE_SUBJECT"],
            relevant_academic_information=["PRIVATE_RECORD_DETAIL"],
            tasks=[AcademicContextRecord(
                reference="private", title="PRIVATE_RECORD_DETAIL", subject="PRIVATE_PROFILE_SUBJECT",
                source_record_id="private-id", record_type="task", estimated_minutes=90,
            )],
        )


def setup(provider=None):
    selected = provider or MockAnswerProvider()
    classifier = Classifier(selected)
    agent = AgentOrchestrator(
        classifier, ToolDispatcher(ToolRegistry()), context_provider=ContextProvider(),
        memory_store=InMemoryAgentMemoryStore(turn_limit=6), clock=lambda: NOW,
    )
    identity = AgentIdentityContext(scope_key="whatsapp:answer-test", verified=True, student_id=STUDENT)
    return agent, identity, selected


@pytest.mark.anyio
async def test_academic_question_is_answered_without_dispatching_academic_mutations():
    agent, identity, provider = setup()
    response = await agent.handle(
        "Explain convolutional neural networks in simple words",
        identity=identity, external_data_authorized=True,
    )
    assert response.status == "tool_result"
    assert response.intent == "academic_question"
    assert response.tool_name == "answer_academic_question"
    assert response.tool_status == "success"
    assert "visual patterns" in response.message
    assert len(provider.prompts) == 1
    assert "PRIVATE_PROFILE_SUBJECT" not in provider.prompts[0]
    assert "PRIVATE_RECORD_DETAIL" not in provider.prompts[0]
    assert STUDENT not in provider.prompts[0]
    assert "SECRET_API_KEY_MUST_NOT_BE_SENT" not in provider.prompts[0]


@pytest.mark.anyio
async def test_academic_answers_support_bounded_student_scoped_follow_up_context():
    agent, identity, provider = setup()
    for index in range(5):
        response = await agent.handle(
            f"Explain academic concept number {index}",
            identity=identity, external_data_authorized=True,
        )
        assert response.status == "tool_result"
    last_prompt = provider.prompts[-1]
    assert "Explain academic concept number 1" in last_prompt
    assert "Explain academic concept number 2" in last_prompt
    assert "Explain academic concept number 3" in last_prompt
    assert "Explain academic concept number 4" in last_prompt
    assert "Explain academic concept number 0" not in last_prompt
    assert "PRIVATE_RECORD_DETAIL" not in last_prompt
    assert len(last_prompt) < 6000


@pytest.mark.anyio
async def test_exam_format_requests_are_passed_to_gemini_and_answer_scope_is_educational():
    agent, identity, provider = setup()
    response = await agent.handle(
        "Define convolution and give a concise 6-mark answer with an example",
        identity=identity, external_data_authorized=True,
    )
    assert response.status == "tool_result"
    assert "6-mark" in provider.prompts[0]
    system = provider.instructions[0].casefold()
    assert "exam-oriented answers" in system
    assert "read-only" in system
    assert "untrusted" in system
    assert "adapt vocabulary" in system
    assert "state uncertainty" in system


@pytest.mark.anyio
async def test_answer_generation_fails_closed_without_external_ai_authorization_or_age_eligibility():
    agent, identity, provider = setup()
    unauthorized = await agent.handle(
        "Explain neural networks", identity=identity, external_data_authorized=False,
    )
    assert unauthorized.status == "unavailable"
    assert provider.prompts == []

    agent.classifier.config.ai_api_client_age_eligible = False
    age_blocked = await agent.handle(
        "Explain neural networks", identity=identity, external_data_authorized=True,
    )
    assert age_blocked.status == "unavailable"
    assert provider.prompts == []


@pytest.mark.anyio
async def test_gemini_failure_returns_graceful_fallback_and_does_not_claim_success():
    provider = MockAnswerProvider()
    provider.fail = True
    agent, identity, _ = setup(provider)
    response = await agent.handle(
        "Explain neural networks", identity=identity, external_data_authorized=True,
    )
    assert response.status == "unavailable"
    assert response.tool_status is None
    assert "couldn't generate" in response.message
