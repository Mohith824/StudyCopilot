from datetime import date, datetime, timezone

import pytest
from bson import ObjectId

from app.ai.tool_registry import ToolDispatcher, ToolRegistry
from app.schemas.ai_agent import (
    AcademicContextRecord,
    AgentIdentityContext,
    StudentAgentContext,
    StudyPreferences,
)
from app.services.adaptive_scheduling_service import AdaptiveSchedulingService
from app.services.ai_agent_orchestrator import AgentOrchestrator, InMemoryAgentMemoryStore
from app.services.student_memory_service import StudentMemoryService
from app.schemas.student_memory import StudentMemoryCreate
from app.services.study_planning_service import StudyPlanningService
from app.services.whatsapp_academic_agent_service import WhatsAppAcademicAgentService


STUDENT = str(ObjectId("65a000000000000000000001"))
NOW = datetime(2035, 2, 12, 4, 30, tzinfo=timezone.utc)


class MemoryFacts:
    def __init__(self):
        self.rows = {}

    async def create_fact(self, owner, entry):
        key = (owner, entry.kind, entry.source_reference)
        return self.rows.setdefault(key, entry)

    async def prune_facts(self, *_args, **_kwargs):
        return None

    async def list_facts(self, owner, *, now, limit):
        return [entry for (student_id, _, _), entry in self.rows.items()
                if student_id == owner and (entry.expires_at is None or entry.expires_at > now)][:limit]

    async def correct_fact(self, owner, memory_id, expected_version, changes):
        for key, entry in list(self.rows.items()):
            if key[0] == owner and entry.memory_id == memory_id and entry.state_version == expected_version:
                updated = entry.model_copy(update={**changes, "state_version": expected_version + 1, "updated_at": NOW})
                self.rows[key] = updated
                return updated
        raise RuntimeError("memory correction conflict")

    async def delete_fact(self, owner, memory_id):
        for key, entry in list(self.rows.items()):
            if key[0] == owner and entry.memory_id == memory_id:
                del self.rows[key]
                return True
        return False


class ContextProvider:
    def __init__(self):
        self.value = StudentAgentContext(
            student_id=STUDENT,
            subjects=["Artificial Intelligence", "Computer Vision"],
            timezone="Asia/Kolkata",
            study_preferences=StudyPreferences(study_start="18:00", study_end="22:00"),
            tasks=[
                AcademicContextRecord(reference="CV report", title="CV report", subject="Computer Vision",
                    due_date=date(2035, 2, 14), source_record_id="cv-task", record_type="task",
                    estimated_minutes=100, priority="medium"),
                AcademicContextRecord(reference="AI reading", title="AI reading", subject="Artificial Intelligence",
                    due_date=date(2035, 2, 15), source_record_id="ai-task", record_type="task",
                    estimated_minutes=100, priority="medium"),
            ],
        )

    async def get_context(self, student_id):
        assert student_id == STUDENT
        return self.value


class NeverClassify:
    def __init__(self):
        self.calls = 0

    async def classify(self, *_args, **_kwargs):
        self.calls += 1
        raise AssertionError("explicit memory requests must stay local")


class PlanRepository:
    async def get(self, *_args):
        return None

    async def list_for_student(self, *_args, **_kwargs):
        return []


class RecommendationStub:
    async def generate(self, *_args, **_kwargs):
        return []


def setup():
    provider = ContextProvider()
    facts = MemoryFacts()
    memory = StudentMemoryService(facts, context_limit=10, clock=lambda: NOW)
    classifier = NeverClassify()
    agent = AgentOrchestrator(
        classifier, ToolDispatcher(ToolRegistry()), context_provider=provider,
        memory_store=InMemoryAgentMemoryStore(), clock=lambda: NOW,
    )
    service = WhatsAppAcademicAgentService(agent, memory)
    identity = AgentIdentityContext(scope_key="whatsapp:synthetic-scope", verified=True, student_id=STUDENT)
    return service, agent, identity, classifier, memory, facts, provider


@pytest.mark.anyio
async def test_explicit_difficult_subject_requires_confirmation_then_persists_across_adapter_restart():
    service, agent, identity, classifier, memory, facts, _ = setup()
    request = await service.handle(
        "Remember that Computer Vision is a difficult subject for me.",
        identity=identity, source_message_id="memory-request-1",
    )
    assert request.status == "confirmation_required"
    assert "Computer Vision is a difficult subject for you" in request.message
    assert facts.rows == {}
    assert classifier.calls == 0

    restarted_adapter = WhatsAppAcademicAgentService(agent, memory)
    confirmed = await restarted_adapter.handle("CONFIRM", identity=identity, source_message_id="memory-confirm-1")
    assert confirmed.tool_status == "success"
    assert "Remembered: Computer Vision is a difficult subject for you." == confirmed.message
    entries = await memory.retrieve(STUDENT, query="Computer Vision difficult subject")
    assert len(entries) == 1
    assert entries[0].kind == "difficult_subject"
    assert entries[0].subject == "Computer Vision"
    assert entries[0].provenance == "explicit_student"

    visible = await restarted_adapter.handle("What do you remember about me?", identity=identity)
    assert visible.status == "tool_result"
    assert "Computer Vision" in visible.message
    assert "difficult subject" in visible.message
    assert classifier.calls == 0

    # Repeating and confirming the same structured fact is idempotent.
    duplicate_request = await restarted_adapter.handle(
        "Remember that Computer Vision is a difficult subject for me.",
        identity=identity, source_message_id="memory-request-2",
    )
    assert duplicate_request.status == "confirmation_required"
    await restarted_adapter.handle("CONFIRM", identity=identity, source_message_id="memory-confirm-2")
    assert len(facts.rows) == 1


@pytest.mark.anyio
async def test_duration_and_subject_first_preferences_are_validated_and_stored_as_explicit_facts():
    service, _, identity, classifier, memory, facts, _ = setup()
    for request_text, message_id in (
        ("Remember that I prefer 30-minute study sessions.", "duration-request"),
        ("Remember that I prefer studying AI first.", "subject-request"),
    ):
        preview = await service.handle(request_text, identity=identity, source_message_id=message_id)
        assert preview.status == "confirmation_required"
        await service.handle("CONFIRM", identity=identity, source_message_id=message_id + "-confirm")

    entries = await memory.retrieve(STUDENT, query="study sessions AI first", limit=10)
    assert {entry.kind for entry in entries} == {"preferred_study_duration", "subject_preference"}
    duration = next(entry for entry in entries if entry.kind == "preferred_study_duration")
    preference = next(entry for entry in entries if entry.kind == "subject_preference")
    assert duration.duration_minutes == 30
    assert preference.subject == "Artificial Intelligence"
    assert all(entry.provenance == "explicit_student" for entry in entries)
    assert classifier.calls == 0
    assert len(facts.rows) == 2

    invalid_duration = await service.handle(
        "Remember that I prefer 120-minute study sessions.", identity=identity,
        source_message_id="duration-invalid",
    )
    assert invalid_duration.status == "clarification"
    assert "20 and 90" in invalid_duration.message
    unknown_subject = await service.handle(
        "Remember that I prefer studying Biology first.", identity=identity,
        source_message_id="subject-invalid",
    )
    assert unknown_subject.status == "clarification"
    assert len(facts.rows) == 2


@pytest.mark.anyio
async def test_saved_explicit_memory_is_consumed_by_adaptive_planning():
    service, _, identity, _, memory, _, provider = setup()
    for request_text, message_id in (
        ("Remember that Computer Vision is a difficult subject for me.", "adaptive-difficulty"),
        ("Remember that I prefer 30-minute study sessions.", "adaptive-duration"),
    ):
        await service.handle(request_text, identity=identity, source_message_id=message_id)
        await service.handle("CONFIRM", identity=identity, source_message_id=message_id + "-confirm")

    class BasePlanner(StudyPlanningService):
        def __init__(self):
            super().__init__(PlanRepository(), provider, clock=lambda: NOW, session_block_minutes=50)
            self.preview_kwargs = None

        async def preview(self, student_id, **kwargs):
            self.preview_kwargs = kwargs
            return await super().preview(student_id, **kwargs)

    planner = BasePlanner()
    adaptive = AdaptiveSchedulingService(
        planner, PlanRepository(), memory.repository, RecommendationStub(), clock=lambda: NOW,
    )
    result = await adaptive.preview(
        STUDENT, period="daily", start_date=date(2035, 2, 12), available_minutes=90,
        subjects=["Computer Vision"], preferences={"study_start": "18:00", "study_end": "22:00"},
    )
    assert result.plan.adaptive_mode == "adapted"
    assert planner.preview_kwargs["adaptive_session_block_minutes"] == 40
    assert planner.preview_kwargs["priority_overrides"]["CV report"] == "high"


@pytest.mark.anyio
async def test_memory_controls_route_deterministically_and_validate_field_against_memory_kind():
    service, _, identity, classifier, memory, facts, _ = setup()
    difficult = await memory.remember(STUDENT, StudentMemoryCreate(
        kind="difficult_subject", value="Student-declared difficult subject",
        subject="Computer Vision", source_reference="test:difficult-cv",
    ))
    duration = await memory.remember(STUDENT, StudentMemoryCreate(
        kind="preferred_study_duration", value="Prefers 30-minute study sessions",
        duration_minutes=30, source_reference="test:duration",
    ))

    viewed = await service.handle("MEMORY", identity=identity, source_message_id="control-view")
    assert viewed.status == "tool_result"
    assert "Computer Vision" in viewed.message

    corrected_value = await service.handle(
        f"MEMORY   CORRECT {difficult.memory_id} value=I want more practice",
        identity=identity, source_message_id="control-value",
    )
    assert corrected_value.tool_status == "success"
    corrected_subject = await service.handle(
        f"MEMORY CORRECT {difficult.memory_id} subject=AI",
        identity=identity, source_message_id="control-subject",
    )
    assert corrected_subject.tool_status == "success"
    current_difficult = next(entry for entry in await memory.retrieve(STUDENT, limit=10)
                             if entry.memory_id == difficult.memory_id)
    assert current_difficult.value == "I want more practice"
    assert current_difficult.subject == "Artificial Intelligence"

    corrected_duration = await service.handle(
        f"MEMORY CORRECT {duration.memory_id} duration_minutes=45",
        identity=identity, source_message_id="control-duration",
    )
    assert corrected_duration.tool_status == "success"
    current_duration = next(entry for entry in await memory.retrieve(STUDENT, limit=10)
                            if entry.memory_id == duration.memory_id)
    assert current_duration.duration_minutes == 45

    invalid_type = await service.handle(
        f"MEMORY CORRECT {difficult.memory_id} duration_minutes=30",
        identity=identity, source_message_id="control-invalid-type",
    )
    assert invalid_type.status == "clarification"
    assert "only be corrected" in invalid_type.message
    invalid_subject_type = await service.handle(
        f"MEMORY CORRECT {duration.memory_id} subject=AI",
        identity=identity, source_message_id="control-invalid-subject-type",
    )
    assert invalid_subject_type.status == "clarification"

    deleted = await service.handle(
        f"MEMORY DELETE {duration.memory_id}", identity=identity, source_message_id="control-delete",
    )
    assert deleted.tool_status == "success"
    assert all(entry.memory_id != duration.memory_id for entry in await memory.retrieve(STUDENT, limit=10))
    assert classifier.calls == 0


@pytest.mark.anyio
async def test_malformed_memory_commands_return_local_usage_and_never_call_classifier():
    service, _, identity, classifier, _, _, _ = setup()
    for index, command in enumerate((
        "MEMORY DELETE",
        "MEMORY CORRECT id! duration_minutes=30",
        "MEMORY CORRECT 123 unknown=value",
        "MEMORY DELETE id with extra text",
    )):
        response = await service.handle(command, identity=identity, source_message_id=f"malformed-{index}")
        assert response.status == "clarification"
        assert "Memory commands:" in response.message
    assert classifier.calls == 0
