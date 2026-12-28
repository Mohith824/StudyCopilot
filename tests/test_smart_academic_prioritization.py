from datetime import date, datetime, timedelta, timezone
from types import SimpleNamespace

import pytest
from bson import BSON, ObjectId

from app.ai.tool_registry import ToolDefinition, ToolDispatcher, ToolExecutionContext, ToolPreviewResult, ToolRegistry
from app.ai.academic_tools import create_academic_tool_registry
from bson import ObjectId
from app.schemas.ai_agent import (
    AgentIdentityContext, AgentConversationMemory, PendingStudyPlanOffer, StudyPlanGenerateArgs,
    StudyPlanToolOutput, StudentAgentContext, AcademicContextRecord,
)
from app.schemas.ai_intent import AcademicEntities, AcademicIntent, AcademicIntentResult
from app.services.academic_recommendation_service import AcademicRecommendationService
from app.services.ai_agent_orchestrator import AgentOrchestrator, InMemoryAgentMemoryStore
from app.services.adaptive_scheduling_service import AdaptiveSchedulingService
from app.database.student_memory_repository import StudentMemoryRepository
from app.services.mongo_agent_memory_store import MongoAgentMemoryStore
from app.services.student_progress_service import StudentProgressService
from app.services.study_planning_service import StudyPlanningService
from app.services.academic_context_service import AcademicContextService
from app.services.whatsapp_academic_agent_service import WhatsAppAcademicAgentService


STUDENT = str(ObjectId("65a000000000000000000003"))
NOW = datetime(2026, 12, 28, 8, 0, tzinfo=timezone.utc)


def make_context(*, due=date(2026, 12, 31), estimate=120):
    assignment = AcademicContextRecord(
        reference="CNN Report", title="CNN Report", subject="Computer Vision",
        due_date=due, status="pending", source_record_id="synthetic-cnn-report",
        record_type="assignment", estimated_minutes=estimate, priority="high",
    )
    exam = AcademicContextRecord(
        reference="Computer Vision exam", title="Computer Vision exam", subject="Computer Vision",
        due_date=date(2027, 1, 5), status="pending", source_record_id="synthetic-cv-exam",
        record_type="exam", estimated_minutes=None, priority="high",
    )
    return StudentAgentContext(
        student_id=STUDENT, subjects=["Computer Vision", "AI"], timezone="Asia/Kolkata",
        study_preferences={"study_start": "18:00", "study_end": "22:00", "daily_study_minutes": 60},
        assignments=[assignment], exams=[exam],
    )


class Context:
    def __init__(self, context):
        self.context = context

    async def get_context(self, student_id):
        assert student_id == self.context.student_id
        return self.context


class Planner:
    def __init__(self):
        self.calls = []

    async def ranked_priorities(self, student_id, today):
        assert student_id == STUDENT
        self.calls.append(today)
        return [
            {"source_id": "synthetic-cnn-report", "title": "CNN Report", "score": 90,
             "explanation": "deadline priority"},
            {"source_id": "synthetic-cv-exam", "title": "Computer Vision exam", "score": 70,
             "explanation": "exam urgency"},
        ]


class Preferences:
    async def retrieve(self, student_id, **_kwargs):
        assert student_id == STUDENT
        return [SimpleNamespace(kind="difficult_subject", provenance="explicit_student", subject="Computer Vision")]


class UnusedClassifier:
    async def classify(self, *_args, **_kwargs):
        raise AssertionError("deterministic prioritization and offer acceptance must not call Gemini")


def make_service(context=None, memory_store=None):
    context = context or make_context()
    planner = Planner()
    saved = []
    preview_args = []

    async def save(args, security):
        saved.append((security.student_id, args.model_dump()))
        return StudyPlanToolOutput(
            status="success", message="Study plan saved.", timezone="Asia/Kolkata",
            sessions=[{"subject": "Computer Vision", "activity": "CNN Report",
                       "starts_at": datetime(2026, 12, 28, 12, 30, tzinfo=timezone.utc),
                       "duration_minutes": 40, "duration_is_estimated": True}],
        )

    async def preview(args, security):
        preview_args.append((security.student_id, args.model_dump()))
        return ToolPreviewResult(
            output=StudyPlanToolOutput(
                status="success", message="Preview ready.", timezone="Asia/Kolkata", preview=True,
                sessions=[{"subject": "Computer Vision", "activity": "CNN Report", "starts_at": datetime(2026, 12, 28, 12, 30, tzinfo=timezone.utc),
                           "duration_minutes": 40, "duration_is_estimated": True}],
            ),
            trusted_payload={"preview": {"synthetic": True}},
        )

    registry = ToolRegistry()
    registry.register(ToolDefinition(
        "generate_study_plan", StudyPlanGenerateArgs, StudyPlanToolOutput,
        handler=save, mutating=True, preview_handler=preview,
    ))
    agent = AgentOrchestrator(
        UnusedClassifier(), ToolDispatcher(registry), context_provider=Context(context),
        memory_store=memory_store or InMemoryAgentMemoryStore(), clock=lambda: NOW,
    )
    agent.study_planning_service = planner
    service = WhatsAppAcademicAgentService(agent, Preferences())
    identity = AgentIdentityContext(scope_key="verified-whatsapp-synthetic", verified=True, student_id=context.student_id)
    return service, agent, identity, planner, preview_args, saved


@pytest.mark.anyio
async def test_personalized_prioritization_reuses_ranked_deadlines_and_explicit_difficult_subject_memory():
    service, _agent, identity, planner, _preview_args, _saved = make_service()
    response = await service.handle("I only have one hour to study today. What should I focus on?", identity=identity)

    assert response.tool_status == "success"
    assert "CNN Report" in response.message
    assert "31 December" in response.message
    assert "60 minutes available" in response.message
    assert "you've also mentioned that computer vision is difficult" in response.message.casefold()
    assert "prepare a study plan" in response.message
    assert planner.calls == [date(2026, 12, 28)]


@pytest.mark.anyio
async def test_estimated_workload_over_capacity_and_missing_estimates_are_distinguished():
    context = make_context(estimate=600)
    context.exams[0] = context.exams[0].model_copy(update={"estimated_minutes": 30})
    service, _agent, identity, *_ = make_service(context)
    answer = await service.handle("Do I have too much academic work this week?", identity=identity)
    assert "600 minutes" in answer.message
    assert "420 minutes" in answer.message
    assert "above" in answer.message

    missing_context = make_context(estimate=None)
    service, _agent, identity, *_ = make_service(missing_context)
    answer = await service.handle("Can I finish my pending assignments before their deadlines?", identity=identity)
    assert "no duration estimate" in answer.message
    assert "can't determine" in answer.message


@pytest.mark.anyio
async def test_empty_and_overdue_workload_answers_are_evidence_based():
    context = make_context(due=date(2026, 12, 27))
    service, _agent, identity, *_ = make_service(context)
    response = await service.handle("Am I falling behind?", identity=identity)
    assert "1 overdue" in response.message
    assert "not your academic ability" in response.message

    empty = StudentAgentContext(student_id=STUDENT, subjects=["AI"], timezone="Asia/Kolkata")
    service, _agent, identity, *_ = make_service(empty)
    response = await service.handle("What should I study today?", identity=identity)
    assert "don't see open tasks" in response.message
    assert "plan" not in response.message.casefold()


@pytest.mark.anyio
async def test_assignment_feasibility_checks_each_deadline_not_only_total_capacity():
    context = make_context()
    context.assignments = [
        context.assignments[0].model_copy(update={"due_date": date(2026, 12, 29), "estimated_minutes": 180}),
        context.assignments[0].model_copy(update={"title": "Short Review", "reference": "Short Review",
            "source_record_id": "synthetic-short-review", "due_date": date(2026, 12, 31), "estimated_minutes": 30}),
    ]
    service, _agent, identity, *_ = make_service(context)
    response = await service.handle("Can I finish my pending assignments before their deadlines?", identity=identity)
    assert "by 29 december" in response.message.casefold()
    assert "deadlines may be at risk" in response.message.casefold()


@pytest.mark.anyio
async def test_acceptance_previews_exact_schedule_and_requires_separate_confirmation_to_save():
    service, agent, identity, _planner, preview_args, saved = make_service()
    offer = await service.handle("I only have 60 minutes to study today. What should I study?", identity=identity)
    assert "Would you like me to prepare" in offer.message
    assert not preview_args and not saved

    preview = await service.handle("Yes, please", identity=identity, source_message_id="synthetic-accept-plan")
    assert preview.status == "confirmation_required", (preview.message, preview_args, saved)
    assert "Proposed schedule" in preview.message
    assert "CNN Report" in preview.message
    assert "CONFIRM" in preview.message
    assert len(preview_args) == 1 and not saved
    assert preview_args[0][1]["available_minutes"] == 60
    assert preview_args[0][1]["subjects"] == ["Computer Vision", "AI"]

    confirmed = await service.handle("CONFIRM", identity=identity, source_message_id="synthetic-confirm-plan")
    assert confirmed.tool_status == "success"
    assert "Confirmed schedule" in confirmed.message
    assert "CNN Report" in confirmed.message
    assert len(saved) == 1


@pytest.mark.anyio
async def test_offer_acceptance_preview_and_confirmation_round_trip_through_bson_store():
    class BsonCollection:
        def __init__(self): self.document = None
        async def insert_one(self, document):
            BSON.encode(document)
            self.document = dict(document)
            return SimpleNamespace(inserted_id=ObjectId())
        async def find_one(self, selector):
            if self.document and all(self.document.get(key) == value for key, value in selector.items()):
                return self.document
            return None
        async def find_one_and_update(self, selector, update, **_kwargs):
            if not self.document or not all(self.document.get(key) == value for key, value in selector.items()):
                return None
            updated = {**self.document, **update["$set"]}
            updated["state_version"] = self.document["state_version"] + update["$inc"]["state_version"]
            BSON.encode(updated)
            self.document = updated
            return updated

    class Database:
        def __init__(self): self.collections = {}
        def __getitem__(self, name): return self.collections.setdefault(name, BsonCollection())

    database = Database()
    memory_store = MongoAgentMemoryStore(StudentMemoryRepository(database), clock=lambda: NOW)
    service, _agent, identity, _planner, preview_args, saved = make_service(memory_store=memory_store)

    offer = await service.handle("I have one hour today. What should I focus on?", identity=identity)
    assert "Would you like me to prepare" in offer.message
    assert not saved
    preview = await service.handle("Yes, please", identity=identity, source_message_id="bson-plan-preview")
    assert preview.status == "confirmation_required"
    assert "Proposed schedule" in preview.message
    assert not saved
    confirmed = await service.handle("CONFIRM", identity=identity, source_message_id="bson-plan-confirm")
    assert confirmed.tool_status == "success"
    assert "Confirmed schedule" in confirmed.message
    assert len(preview_args) == len(saved) == 1


@pytest.mark.anyio
async def test_time_answer_after_plan_offer_creates_preview_but_does_not_save():
    context = make_context()
    context.study_preferences.daily_study_minutes = None
    service, _agent, identity, _planner, preview_args, saved = make_service(context)
    offer = await service.handle("What should I study today?", identity=identity)
    assert "Tell me how many minutes" in offer.message

    preview = await service.handle("I have 45 minutes", identity=identity)
    assert preview.status == "confirmation_required"
    assert "Proposed schedule" in preview.message
    assert preview_args[0][1]["available_minutes"] == 45
    assert not saved


@pytest.mark.anyio
async def test_plan_offer_is_student_scoped_and_does_not_prepare_for_another_student():
    service, _agent, identity, _planner, preview_args, saved = make_service()
    await service.handle("I have one hour today. What should I focus on?", identity=identity)
    other = identity.model_copy(update={"scope_key": "other-scope", "student_id": "different-student"})
    response = await service.handle("Yes, please", identity=other)
    assert not preview_args and not saved
    assert "CNN Report" not in response.message


@pytest.mark.anyio
async def test_live_style_context_with_nullable_mongo_profile_fields_does_not_fall_into_generic_failure():
    owner = ObjectId()

    class StudentRepository:
        async def get_student_by_id(self, requested):
            assert requested == owner
            return {"_id": owner, "subjects": None, "timezone": None, "preferences": None}

    class Academics:
        async def list(self, *_args, **_kwargs):
            return []

    class Exams:
        async def list(self, *_args, **_kwargs):
            return []

    context_provider = AcademicContextService(StudentRepository(), Academics(), Exams())
    context = await context_provider.get_context(str(owner))
    assert context.subjects == []
    assert context.timezone == "Asia/Kolkata"
    assert context.study_preferences.study_start == "08:00"
    assert context.study_preferences.study_end == "20:00"

    planner = StudyPlanningService(None, context_provider, clock=lambda: NOW)
    agent = AgentOrchestrator(
        UnusedClassifier(), ToolDispatcher(ToolRegistry()), context_provider=context_provider,
        memory_store=InMemoryAgentMemoryStore(), clock=lambda: NOW,
    )
    agent.study_planning_service = planner
    service = WhatsAppAcademicAgentService(agent)
    identity = AgentIdentityContext(scope_key="mongo-null-profile", verified=True, student_id=str(owner))
    response = await service.handle("What should I focus on today?", identity=identity)
    assert response.tool_status == "success"
    assert "couldn't review" not in response.message
    assert "don't see open tasks" in response.message


@pytest.mark.anyio
async def test_smart_guidance_diagnostics_are_stage_and_exception_type_only(caplog):
    service, _agent, identity, planner, *_ = make_service()

    async def fail(_student_id, _today):
        raise ValueError("private message and student data must not be logged")

    planner.ranked_priorities = fail
    with caplog.at_level("ERROR", logger="app.services.whatsapp_academic_agent_service"):
        response = await service.handle("What should I focus on today?", identity=identity)
    assert response.status == "unavailable"
    assert "stage=priority_ranking" in caplog.text
    assert "error_type=ValueError" in caplog.text
    assert "private message" not in caplog.text
    assert STUDENT not in caplog.text


@pytest.mark.anyio
@pytest.mark.parametrize("request_text", [
    "I have 60 minutes today.",
    "Create a study plan for today. I have 60 minutes available.",
    "contextual_offer",
])
async def test_adaptive_plan_paths_work_with_bson_profile_and_conversation_documents(request_text):
    owner = ObjectId(STUDENT)
    context = make_context()
    plans_saved = []

    class PlanRepository:
        async def get(self, *_args): return None
        async def list_for_student(self, *_args, **_kwargs): return []
        async def save_preview(self, _student_id, preview, operation_id):
            plans_saved.append(operation_id)
            return {"current": preview["plan"]}

    class MemoryFacts:
        async def list_facts(self, *_args, **_kwargs): return []

    class Feedback:
        async def list_for_student(self, *_args, **_kwargs): return {}

    profile_doc = BSON(BSON.encode({"_id": owner, "timezone": None, "subjects": context.subjects})).decode()

    class ProgressRepository:
        async def load(self, student_id):
            assert student_id == str(owner)
            return profile_doc, [], [], []

    progress = StudentProgressService(None, None, None, clock=lambda: NOW)
    progress.repository = ProgressRepository()
    plan_repository = PlanRepository()
    base_planner = StudyPlanningService(plan_repository, Context(context), clock=lambda: NOW)
    recommendations = AcademicRecommendationService(
        Context(context), plan_repository, progress, MemoryFacts(), Feedback(), clock=lambda: NOW,
    )
    adaptive = AdaptiveSchedulingService(
        base_planner, plan_repository, MemoryFacts(), recommendations, clock=lambda: NOW,
    )

    class BsonCollection:
        def __init__(self): self.document = None
        async def insert_one(self, document):
            BSON.encode(document)
            self.document = dict(document)
            return SimpleNamespace(inserted_id=ObjectId())
        async def find_one(self, selector):
            if self.document and all(self.document.get(k) == v for k, v in selector.items()):
                return self.document
            return None
        async def find_one_and_update(self, selector, update, **_kwargs):
            if not self.document or not all(self.document.get(k) == v for k, v in selector.items()):
                return None
            changed = {**self.document, **update["$set"]}
            changed["state_version"] = self.document["state_version"] + update["$inc"]["state_version"]
            BSON.encode(changed)
            self.document = changed
            return changed

    class Database:
        def __init__(self): self.collections = {}
        def __getitem__(self, name): return self.collections.setdefault(name, BsonCollection())

    memory_store = MongoAgentMemoryStore(StudentMemoryRepository(Database()), clock=lambda: NOW)

    class Classifier:
        async def classify(self, *_args, **_kwargs):
            return AcademicIntentResult(
                intent=AcademicIntent.GENERATE_STUDY_PLAN,
                entities=AcademicEntities(available_study_minutes=60, study_date=date(2026, 12, 28)),
            )

    registry = create_academic_tool_registry(None, None, study_planner=base_planner, adaptive_planner=adaptive)
    agent = AgentOrchestrator(Classifier(), ToolDispatcher(registry), context_provider=Context(context),
                              memory_store=memory_store, clock=lambda: NOW)
    agent.study_planning_service = base_planner
    agent.adaptive_planner = adaptive
    agent.recommendation_service = recommendations
    agent.progress_service = progress
    service = WhatsAppAcademicAgentService(agent)
    identity = AgentIdentityContext(scope_key="bson-adaptive-plan", verified=True, student_id=STUDENT)

    if request_text == "contextual_offer":
        memory = AgentConversationMemory(
            student_id=STUDENT, updated_at=NOW,
            pending_plan_offer=PendingStudyPlanOffer(
                student_id=STUDENT, study_date=date(2026, 12, 28),
                expires_at=NOW + timedelta(minutes=5),
            ),
        )
        await memory_store.save(agent._memory_key(identity), memory)
        preview = await service.handle("I have 60 minutes today.", identity=identity,
                                       source_message_id="bson-contextual-plan")
    else:
        preview = await service.handle(request_text, identity=identity, source_message_id="bson-direct-plan")

    assert preview.status == "confirmation_required"
    assert "Proposed schedule" in preview.message
    assert not plans_saved
    confirmed = await service.handle("CONFIRM", identity=identity, source_message_id="bson-plan-confirm")
    assert confirmed.tool_status == "success"
    assert "Confirmed schedule" in confirmed.message
    assert len(plans_saved) == 1


@pytest.mark.anyio
async def test_tool_preview_diagnostics_log_only_stage_and_exception_type(caplog):
    async def fail(_args, _context):
        raise ValueError("private student details are never logged")

    registry = ToolRegistry()
    registry.register(ToolDefinition(
        "generate_study_plan", StudyPlanGenerateArgs, StudyPlanToolOutput,
        handler=None, preview_handler=fail,
    ))
    dispatcher = ToolDispatcher(registry)
    with caplog.at_level("ERROR", logger="app.ai.tool_registry"):
        result = await dispatcher.preview(
            "generate_study_plan",
            {"available_minutes": 60, "study_date": "2026-12-28", "subjects": []},
            execution_context=ToolExecutionContext(STUDENT, True, "synthetic-preview-diagnostic"),
        )
    assert result.output.status == "failed"
    assert "stage=preview" in caplog.text and "error_type=ValueError" in caplog.text
    assert "private student details" not in caplog.text
    assert STUDENT not in caplog.text
