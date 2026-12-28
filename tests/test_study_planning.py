"""Synthetic tests for deterministic planning and durable plan contracts."""

from datetime import date, datetime, timedelta, timezone
from types import SimpleNamespace
from bson import BSON, ObjectId
import pytest

from app.database.study_plan_repository import StudyPlanConflict
from app.ai.academic_tools import create_academic_tool_registry
from app.ai.tool_registry import ToolDispatcher, ToolExecutionContext
from app.schemas.ai_agent import AcademicContextRecord, StudentAgentContext, StudyPreferences
from app.schemas.ai_agent import AgentIdentityContext
from app.schemas.ai_intent import AcademicEntities, AcademicIntent, AcademicIntentResult
from app.services.ai_agent_orchestrator import AgentOrchestrator, InMemoryAgentMemoryStore
from app.schemas.study_plan import StudyPlanPreview
from app.services.study_planning_service import StudyPlanningService
from app.services.whatsapp_academic_agent_service import WhatsAppAcademicAgentService
from app.services.student_progress_service import StudentProgressService
from app.services.adaptive_scheduling_service import AdaptiveSchedulingService


STUDENT = str(ObjectId())
NOW = datetime(2030, 5, 1, 6, 0, tzinfo=timezone.utc)  # noon in Kolkata


def record(title, *, kind="task", due=None, minutes=90, priority="medium", status="pending", source=None, subject="AI"):
    return AcademicContextRecord(
        reference=title, title=title, subject=subject, due_date=due, status=status,
        source_record_id=source or str(ObjectId()), record_type=kind,
        estimated_minutes=minutes, priority=priority,
    )


def context(*, tasks=None, assignments=None, exams=None, subjects=None):
    return StudentAgentContext(
        student_id=STUDENT, subjects=subjects or ["AI", "Math"], timezone="Asia/Kolkata",
        study_preferences=StudyPreferences(study_start="08:00", study_end="20:00", daily_study_minutes=120),
        tasks=tasks or [], assignments=assignments or [], exams=exams or [],
    )


class FakeContext:
    def __init__(self, value):
        self.value = value

    async def get_context(self, student_id):
        return self.value


class FakeRepo:
    def __init__(self):
        self.doc = None
        self.saved = []
        self.fail = False

    async def get(self, student_id, period, start_date):
        if self.fail:
            raise RuntimeError("database credentials")
        if self.doc and self.doc["period"] == period and self.doc["start_date"] == start_date.isoformat():
            return self.doc
        return None

    async def list_for_student(self, student_id, limit=1000):
        return [self.doc] if self.doc and self.doc.get("student_id") == student_id else []

    async def save_preview(self, student_id, preview, operation_id):
        if self.fail:
            raise RuntimeError("private database details")
        if self.doc and operation_id in self.doc.get("applied_operations", {}):
            if self.doc["applied_operations"][operation_id] == preview["plan"]["operation_digest"]:
                return self.doc
            raise StudyPlanConflict
        if self.doc and (preview["expected_plan_version"] != self.doc["plan_version"] or
                         preview["expected_state_version"] != self.doc["state_version"]):
            raise StudyPlanConflict
        plan = preview["plan"]
        self.doc = {"student_id": student_id, "period": plan["period"], "start_date": plan["start_date"],
                    "plan_id": plan["plan_id"], "plan_version": plan["plan_version"],
                    "state_version": preview["expected_state_version"], "current": plan,
                    "history": [], "applied_session_operations": [],
                    "applied_operations": {operation_id: plan["operation_digest"]}}
        self.saved.append(operation_id)
        return self.doc

    async def update_session(self, student_id, selector, state_version, operation_id, session_id, changes):
        if self.fail:
            raise RuntimeError("db")
        if not self.doc or state_version != self.doc["state_version"] or selector["plan_version"] != self.doc["plan_version"]:
            return None
        if operation_id in self.doc["applied_session_operations"]:
            return None
        for session in self.doc["current"]["sessions"]:
            if session["session_id"] == session_id:
                session.update(changes)
                self.doc["state_version"] += 1
                self.doc["applied_session_operations"].append(operation_id)
                return self.doc
        return None


def planner(ctx=None, repo=None, *, clock=None):
    return StudyPlanningService(repo or FakeRepo(), FakeContext(ctx or context()), clock=clock or (lambda: NOW),
                                session_block_minutes=50, break_minutes=10)


@pytest.mark.anyio
async def test_priority_scoring_is_weighted_and_deterministic_ties_use_title():
    items = [record("Zulu", source="b"), record("Alpha", source="a")]
    plan = await planner(context(tasks=items)).preview(
        STUDENT, period="daily", start_date=date(2030, 5, 1), available_minutes=120,
        subjects=["AI"], preferences={"study_start": "12:00", "study_end": "20:00"},
    )
    assert [s.source_title for s in plan.plan.sessions][:1] == ["Alpha"]
    assert {s.source_title for s in plan.plan.sessions} == {"Alpha", "Zulu"}
    assert plan.plan.sessions[0].priority_score == plan.plan.sessions[1].priority_score
    assert "Score" in plan.plan.sessions[0].priority_explanation


@pytest.mark.anyio
async def test_overdue_and_exam_urgency_raise_priority_and_competing_work_splits():
    tasks = [record("later", due=date(2030, 5, 8), minutes=100), record("overdue", due=date(2030, 4, 30), minutes=100)]
    exams = [record("exam", kind="exam", due=date(2030, 5, 2), minutes=140, priority="high")]
    result = await planner(context(tasks=tasks, exams=exams)).preview(
        STUDENT, period="weekly", start_date=date(2030, 5, 1), available_minutes=60,
        subjects=["AI"], preferences={"study_start": "12:00", "study_end": "20:00"},
    )
    assert result.plan.sessions
    assert result.plan.sessions[0].source_title == "exam"
    assert all(s.planned_duration_minutes <= 50 for s in result.plan.sessions)
    assert sum(s.planned_duration_minutes for s in result.plan.sessions) <= 7 * 60


@pytest.mark.anyio
async def test_daily_budget_breaks_nonoverlap_and_no_past_sessions():
    ctx = context(tasks=[record("large", minutes=300)])
    result = await planner(ctx).preview(
        STUDENT, period="daily", start_date=date(2030, 4, 1), available_minutes=120,
        subjects=["AI"], preferences={"study_start": "08:00", "study_end": "20:00"},
    )
    assert sum(s.planned_duration_minutes for s in result.plan.sessions) <= 120
    assert all(s.starts_at >= NOW for s in result.plan.sessions)
    ordered = result.plan.sessions
    assert all(a.starts_at + __import__("datetime").timedelta(minutes=a.planned_duration_minutes + 10) <= b.starts_at for a, b in zip(ordered, ordered[1:]))
    assert result.plan.unscheduled_work[0].remaining_minutes == 180


@pytest.mark.anyio
async def test_missing_estimates_are_reported_and_completed_records_excluded():
    ctx = context(tasks=[record("unestimated", minutes=None), record("done", status="completed")])
    result = await planner(ctx).preview(
        STUDENT, period="daily", start_date=date(2030, 5, 1), available_minutes=120,
        subjects=["AI"], preferences={},
    )
    assert result.plan.sessions == []
    assert [(x.source_title, x.reason) for x in result.plan.unscheduled_work] == [("unestimated", "missing_duration_estimate")]


@pytest.mark.anyio
async def test_manual_priority_override_is_validated_and_changes_order():
    ctx = context(tasks=[record("Later", due=date(2030, 5, 14)), record("Low deadline", due=date(2030, 5, 14))])
    result = await planner(ctx).preview(
        STUDENT, period="daily", start_date=date(2030, 5, 1), available_minutes=120,
        subjects=["AI"], preferences={"study_start": "12:00", "study_end": "20:00"},
        priority_overrides={"Low deadline": "high"},
    )
    assert result.plan.sessions[0].source_title == "Low deadline"
    with pytest.raises(ValueError):
        await planner(ctx).preview(STUDENT, period="daily", start_date=date(2030, 5, 1), available_minutes=120,
                                   subjects=["AI"], preferences={}, priority_overrides={"model invented": "high"})


@pytest.mark.anyio
async def test_date_only_deadline_is_preserved_as_date_and_session_timestamp_uses_student_zone():
    item = record("date only", due=date(2030, 5, 2), minutes=50)
    plan = await planner(context(tasks=[item])).preview(
        STUDENT, period="daily", start_date=date(2030, 5, 1), available_minutes=60,
        subjects=["AI"], preferences={"study_start": "13:00", "study_end": "18:00"},
    )
    assert plan.plan.sessions[0].starts_at == datetime(2030, 5, 1, 7, 30, tzinfo=timezone.utc)
    assert item.due_date == date(2030, 5, 2)


@pytest.mark.anyio
async def test_preview_save_uses_exact_confirmed_plan_and_stale_version_is_rejected():
    repo = FakeRepo()
    service = planner(context(tasks=[record("read", minutes=60)]), repo)
    preview = await service.preview(STUDENT, period="daily", start_date=date(2030, 5, 1), available_minutes=60,
                                    subjects=["AI"], preferences={"study_start": "12:00", "study_end": "20:00"})
    saved = await service.save_preview(STUDENT, preview, "confirm-1")
    assert saved.plan_id == preview.plan.plan_id
    assert saved.sessions[0].session_id == preview.plan.sessions[0].session_id
    replay = await service.save_preview(STUDENT, preview, "confirm-1")
    assert replay.sessions[0].session_id == saved.sessions[0].session_id
    with pytest.raises(StudyPlanConflict):
        await service.save_preview(STUDENT, preview, "confirm-2")


@pytest.mark.anyio
async def test_stale_source_context_and_cross_student_access_are_rejected():
    repo = FakeRepo()
    ctx = context(tasks=[record("read", minutes=60)])
    service = planner(ctx, repo)
    preview = await service.preview(STUDENT, period="daily", start_date=date(2030, 5, 1), available_minutes=60,
                                    subjects=["AI"], preferences={"study_start": "12:00", "study_end": "20:00"})
    ctx.tasks[0].estimated_minutes = 120
    with pytest.raises(StudyPlanConflict):
        await service.save_preview(STUDENT, preview, "confirm-1")
    service.context_provider.value.student_id = str(ObjectId())
    with pytest.raises(ValueError):
        await service.preview(str(ObjectId()), period="daily", start_date=date(2030, 5, 1), available_minutes=60,
                              subjects=["AI"], preferences={})


@pytest.mark.anyio
async def test_manual_session_completion_tracks_actual_separately_and_replay_is_idempotent():
    repo = FakeRepo()
    service = planner(context(tasks=[record("read", minutes=60)]), repo,
                      clock=lambda: NOW + timedelta(hours=6))
    preview = await service.preview(STUDENT, period="daily", start_date=date(2030, 5, 1), available_minutes=60,
                                    subjects=["AI"], preferences={"study_start": "12:00", "study_end": "20:00"})
    saved = await service.save_preview(STUDENT, preview, "confirm-1")
    done = await service.update_session(STUDENT, period="daily", start_date=date(2030, 5, 1),
                                        plan_version=1, state_version=0, session_id=saved.sessions[0].session_id,
                                        new_state="completed", operation_id="session-op", actual_completed_minutes=35)
    assert done.sessions[0].planned_duration_minutes == 50
    assert done.sessions[0].actual_completed_minutes == 35
    assert done.sessions[0].completed_at is not None and done.sessions[0].completed_at.utcoffset() == timedelta(0)
    replay = await service.update_session(STUDENT, period="daily", start_date=date(2030, 5, 1),
                                          plan_version=1, state_version=0, session_id=saved.sessions[0].session_id,
                                          new_state="completed", operation_id="session-op", actual_completed_minutes=35)
    assert replay.sessions[0].actual_completed_minutes == 35
    with pytest.raises(StudyPlanConflict):
        await service.update_session(STUDENT, period="daily", start_date=date(2030, 5, 1),
                                     plan_version=1, state_version=0, session_id=saved.sessions[0].session_id,
                                     new_state="skipped", operation_id="stale-op")


@pytest.mark.anyio
async def test_session_cannot_be_started_or_completed_before_its_scheduled_start():
    repo = FakeRepo()
    service = planner(context(tasks=[record("read", minutes=60)]), repo)
    preview = await service.preview(STUDENT, period="daily", start_date=date(2030, 5, 1), available_minutes=60,
                                    subjects=["AI"], preferences={"study_start": "18:00", "study_end": "20:00"})
    saved = await service.save_preview(STUDENT, preview, "confirm-future")
    assert saved.sessions[0].starts_at > NOW
    for new_state in ("in_progress", "completed"):
        with pytest.raises(StudyPlanConflict, match="session_not_started"):
            await service.update_session(STUDENT, period="daily", start_date=date(2030, 5, 1),
                plan_version=1, state_version=0, session_id=saved.sessions[0].session_id,
                new_state=new_state, operation_id=f"premature-{new_state}", actual_completed_minutes=20 if new_state == "completed" else None)
    assert repo.doc["current"]["sessions"][0]["state"] == "pending"
    assert repo.doc["state_version"] == 0


@pytest.mark.anyio
async def test_concurrent_session_updates_allow_one_version_winner_and_skips_keep_actual_unknown():
    import asyncio
    repo = FakeRepo()
    service = planner(context(tasks=[record("read", minutes=60)]), repo)
    preview = await service.preview(STUDENT, period="daily", start_date=date(2030, 5, 1), available_minutes=60,
                                    subjects=["AI"], preferences={"study_start": "12:00", "study_end": "20:00"})
    saved = await service.save_preview(STUDENT, preview, "confirm-1")
    async def update(op):
        return await service.update_session(STUDENT, period="daily", start_date=date(2030, 5, 1),
                                            plan_version=1, state_version=0, session_id=saved.sessions[0].session_id,
                                            new_state="skipped", operation_id=op)
    outcomes = await asyncio.gather(update("skip-a"), update("skip-b"), return_exceptions=True)
    assert sum(not isinstance(outcome, Exception) for outcome in outcomes) == 1
    current = repo.doc["current"]["sessions"][0]
    assert current["state"] == "skipped"
    assert current["actual_completed_minutes"] is None


@pytest.mark.anyio
async def test_database_failure_propagates_without_detail_leak_in_service_contract():
    repo = FakeRepo()
    repo.fail = True
    with pytest.raises(RuntimeError):
        await planner(context(), repo).preview(STUDENT, period="daily", start_date=date(2030, 5, 1),
                                               available_minutes=60, subjects=["AI"], preferences={})


def test_weight_configuration_requires_complete_normalized_weights():
    with pytest.raises(ValueError):
        StudyPlanningService(FakeRepo(), FakeContext(context()), weights={"deadline_proximity": 1.0})


@pytest.mark.anyio
async def test_agent_previews_then_saves_exact_validated_plan_only_after_confirmation():
    ctx = context(tasks=[record("Read chapter", minutes=60)])
    repo = FakeRepo()
    plan_service = planner(ctx, repo)

    class Classifier:
        async def classify(self, text, **kwargs):
            return AcademicIntentResult(
                intent=AcademicIntent.GENERATE_STUDY_PLAN,
                entities=AcademicEntities(available_study_minutes=60, available_study_date=date(2030, 5, 1)),
            )

    class ContextProvider(FakeContext):
        pass

    agent = AgentOrchestrator(
        Classifier(), ToolDispatcher(create_academic_tool_registry(None, None, plan_service)),
        context_provider=ContextProvider(ctx), clock=lambda: NOW,
    )
    identity = AgentIdentityContext(scope_key="synthetic", verified=True, student_id=STUDENT)
    preview = await agent.handle("Plan my study time today", identity=identity, synthetic_input=True)
    assert preview.status == "confirmation_required", preview.model_dump(mode="json")
    assert preview.result_data["preview"] is True
    assert repo.doc is None
    preview_session_id = preview.result_data["sessions"][0]["starts_at"]
    saved = await agent.handle("CONFIRM", identity=identity, synthetic_input=True)
    assert saved.tool_status == "success"
    assert repo.doc["current"]["sessions"][0]["starts_at"] == preview_session_id


@pytest.mark.anyio
async def test_live_scenario_ignores_model_subject_and_previews_then_confirms_relevant_work():
    now = datetime(2026, 12, 27, 6, 30, tzinfo=timezone.utc)  # 12:00 Asia/Kolkata
    cv_assignment = record("CNN Report", kind="assignment", due=date(2026, 12, 30),
                           minutes=120, subject="Computer Vision", source="assignment-cv")
    cv_task = record("Revise CNN architectures", due=date(2026, 12, 29), minutes=60,
                     priority="high", subject="Computer Vision", source="task-cv")
    cv_exam = record("Computer Vision exam", kind="exam", due=date(2027, 1, 5),
                     minutes=None, priority="high", subject="Computer Vision", source="exam-cv")
    ctx = StudentAgentContext(
        student_id=STUDENT,
        subjects=["AI", "Computer Vision", "Data Visualization"],
        timezone="Asia/Kolkata",
        study_preferences=StudyPreferences(study_start="18:00", study_end="22:00"),
        tasks=[cv_task], assignments=[cv_assignment], exams=[cv_exam],
    )
    plan_service = StudyPlanningService(FakeRepo(), FakeContext(ctx), clock=lambda: now,
                                        session_block_minutes=50, break_minutes=10)
    repo = plan_service.repository

    class Classifier:
        async def classify(self, text, **kwargs):
            # Simulate the live provider's unsupported AI subject inference.
            return AcademicIntentResult(
                intent=AcademicIntent.GENERATE_STUDY_PLAN,
                entities=AcademicEntities(
                    subject="AI", available_study_minutes=180,
                    available_study_date=date(2026, 12, 28),
                ),
            )

    agent = AgentOrchestrator(
        Classifier(), ToolDispatcher(create_academic_tool_registry(None, None, plan_service)),
        context_provider=FakeContext(ctx), memory_store=InMemoryAgentMemoryStore(ttl_seconds=3650 * 86_400),
        clock=lambda: now,
    )
    whatsapp = WhatsAppAcademicAgentService(agent)
    identity = AgentIdentityContext(scope_key="synthetic-study-plan", verified=True, student_id=STUDENT)

    preview = await whatsapp.handle(
        "Generate a study plan for tomorrow. I have 180 minutes available.", identity=identity,
        synthetic_input=True, source_message_id="scenario-preview",
    )
    assert preview.status == "confirmation_required"
    assert preview.confirmation_arguments["study_date"] == "2026-12-28"
    assert preview.confirmation_arguments["available_minutes"] == 180
    assert preview.confirmation_arguments["subjects"] == ["AI", "Computer Vision", "Data Visualization"]
    assert preview.result_data["sessions"]
    assert "CNN Report" in preview.message
    assert "Revise CNN architectures" in preview.message
    assert "28 Dec, 18:" in preview.message
    assert "Unscheduled work" in preview.message
    assert "Computer Vision exam" in preview.message
    assert repo.doc is None
    confirmed = await whatsapp.handle("CONFIRM", identity=identity, synthetic_input=True)
    assert confirmed.tool_status == "success"
    assert "Confirmed schedule:" in confirmed.message
    assert "CNN Report" in confirmed.message
    assert "Revise CNN architectures" in confirmed.message
    assert repo.doc["current"]["academic_source_ids"] == ["assignment-cv", "exam-cv", "task-cv"]
    assert sum(item["planned_duration_minutes"] for item in repo.doc["current"]["sessions"]) == 180
    assert all(item["starts_at"].startswith("2026-12-28T") for item in repo.doc["current"]["sessions"])
    assert len(repo.saved) == 1


@pytest.mark.anyio
async def test_empty_tool_subject_filter_uses_authorized_context_with_existing_plan_documents():
    """Mongo-shaped daily/weekly plans and a completed session do not break preview."""
    now = datetime(2026, 12, 28, 8, 0, tzinfo=timezone.utc)
    assignment = record("CNN Report", kind="assignment", due=date(2026, 12, 30),
                        minutes=120, subject="Computer Vision", source="assignment-cv")
    exam = record("Computer Vision exam", kind="exam", due=date(2027, 1, 5),
                  minutes=None, subject="Computer Vision", source="exam-cv")
    ctx = StudentAgentContext(
        student_id=STUDENT, subjects=["Computer Vision", "AI"], timezone="Asia/Kolkata",
        study_preferences=StudyPreferences(study_start="18:00", study_end="22:00", daily_study_minutes=60),
        assignments=[assignment], exams=[exam],
    )

    class Repository:
        def __init__(self):
            self.documents = []

        async def get(self, owner, period, start_date):
            return next((doc for doc in self.documents if doc["student_id"] == ObjectId(owner)
                         and doc["period"] == period and doc["start_date"] == start_date.isoformat()), None)

        async def list_for_student(self, owner, limit=1000):
            return [doc for doc in self.documents if doc["student_id"] == ObjectId(owner)][:limit]

        async def save_preview(self, *_args):
            raise AssertionError("preview must not persist a plan")

    repo = Repository()
    base = StudyPlanningService(repo, FakeContext(ctx), clock=lambda: now, session_block_minutes=50)
    previous = await base.preview(
        STUDENT, period="daily", start_date=date(2026, 12, 28), available_minutes=60,
        subjects=ctx.subjects, preferences={"study_start": "18:00", "study_end": "22:00"},
    )
    current = previous.plan.model_dump(mode="json")
    current["sessions"][0]["state"] = "completed"
    current["sessions"][0]["actual_completed_minutes"] = 35
    current["sessions"][0]["completed_at"] = now.isoformat()
    base_doc = {
        "student_id": ObjectId(STUDENT), "period": "daily", "start_date": "2026-12-28",
        "plan_id": previous.plan.plan_id, "plan_version": 1, "state_version": 1,
        "current": current, "history": [], "applied_session_operations": [],
    }
    repo.documents.append(BSON(BSON.encode(base_doc)).decode())
    weekly = {**base_doc, "period": "weekly", "plan_id": "synthetic-weekly-plan"}
    repo.documents.append(BSON(BSON.encode(weekly)).decode())

    class Facts:
        async def list_facts(self, *_args, **_kwargs):
            return [SimpleNamespace(kind="preferred_study_duration", duration_minutes=40,
                                    subject=None, provenance="explicit_student", updated_at=now)]

    class Recommendations:
        async def generate(self, *_args, **_kwargs):
            return []

    adaptive = AdaptiveSchedulingService(base, repo, Facts(), Recommendations(), clock=lambda: now)
    registry = create_academic_tool_registry(None, None, study_planner=base, adaptive_planner=adaptive)
    result = await ToolDispatcher(registry).preview(
        "generate_study_plan",
        {"available_minutes": 60, "study_date": "2026-12-28", "subjects": [],
         "preferences": {"study_start": "18:00", "study_end": "22:00"}, "period": "daily"},
        execution_context=ToolExecutionContext(
            student_id=STUDENT, verified=True, request_id="empty-subject-preview",
        ),
    )
    assert result.output.status == "success"
    assert result.output.sessions
    stored_plan = result.trusted_payload["preview"]["plan"]
    assert any(session["state"] == "completed" for session in stored_plan["sessions"])
    assert any(item["reason"] == "missing_duration_estimate" for item in result.output.unscheduled)
    assert sum(session["planned_duration_minutes"] for session in stored_plan["sessions"]
               if session["state"] != "completed") <= 60
    assert repo.documents[0]["current"] == current


@pytest.mark.anyio
async def test_known_plan_preview_validation_logs_only_safe_diagnostic_code(caplog):
    from app.ai.tool_registry import ToolDefinition, ToolRegistry
    from app.schemas.ai_agent import StudyPlanToolOutput, StudyPlanGenerateArgs

    async def invalid_scope(_args, _context):
        raise ValueError("subjects must come from authorized student context")

    registry = ToolRegistry()
    registry.register(ToolDefinition(
        "generate_study_plan", StudyPlanGenerateArgs, StudyPlanToolOutput,
        handler=None, preview_handler=invalid_scope,
    ))
    with caplog.at_level("ERROR", logger="app.ai.tool_registry"):
        result = await ToolDispatcher(registry).preview(
            "generate_study_plan",
            {"available_minutes": 60, "study_date": "2026-12-28", "subjects": []},
            execution_context=ToolExecutionContext(STUDENT, True, "safe-validation-diagnostic"),
        )
    assert result.output.status == "failed"
    assert "error_type=ValueError" in caplog.text
    assert "validation_code=invalid_subject_scope" in caplog.text
    assert "subjects must come" not in caplog.text


@pytest.mark.anyio
async def test_unassigned_work_is_scheduled_only_without_a_subject_filter():
    unassigned = record("General reading", subject=None, minutes=40, source="unassigned")
    ctx = context(tasks=[unassigned], subjects=["AI", "Math"])
    service = planner(ctx)
    default_scope = await service.preview(
        STUDENT, period="daily", start_date=date(2030, 5, 1), available_minutes=60,
        subjects=["AI", "Math"], preferences={"study_start": "12:00", "study_end": "20:00"},
    )
    assert len(default_scope.plan.sessions) == 1
    assert default_scope.plan.sessions[0].subject is None
    assert default_scope.plan.academic_source_ids == ["unassigned"]

    explicit_scope = await service.preview(
        STUDENT, period="daily", start_date=date(2030, 5, 1), available_minutes=60,
        subjects=["AI"], preferences={"study_start": "12:00", "study_end": "20:00"},
    )
    assert explicit_scope.plan.sessions == []
    assert explicit_scope.plan.unscheduled_work == []


async def _session_agent_fixture():
    now = [NOW]
    cv_task = record("Review CNNs", due=date(2030, 5, 3), minutes=100,
                     priority="medium", source="session-task-cv", subject="Computer Vision")
    ctx = StudentAgentContext(
        student_id=STUDENT, subjects=["Computer Vision"], timezone="Asia/Kolkata",
        study_preferences=StudyPreferences(study_start="18:00", study_end="22:00"),
        tasks=[cv_task],
    )
    repo = FakeRepo()
    plan_service = StudyPlanningService(repo, FakeContext(ctx), clock=lambda: now[0],
                                        session_block_minutes=50, break_minutes=10)
    preview = await plan_service.preview(
        STUDENT, period="daily", start_date=date(2030, 5, 1), available_minutes=120,
        subjects=["Computer Vision"], preferences={"study_start": "18:00", "study_end": "22:00"},
    )
    await plan_service.save_preview(STUDENT, preview, "seed-session-plan")

    class Classifier:
        async def classify(self, *_args, **_kwargs):
            raise AssertionError("session commands should not reach the academic classifier")

    agent = AgentOrchestrator(
        Classifier(), ToolDispatcher(create_academic_tool_registry(None, None, plan_service)),
        context_provider=FakeContext(ctx), clock=lambda: now[0],
    )
    whatsapp = WhatsAppAcademicAgentService(agent)
    identity = AgentIdentityContext(scope_key="session-test", verified=True, student_id=STUDENT)
    return whatsapp, identity, repo, now


@pytest.mark.anyio
async def test_whatsapp_lists_today_sessions_in_student_local_time():
    whatsapp, identity, _repo, _now = await _session_agent_fixture()
    response = await whatsapp.handle("Show my study sessions for today", identity=identity)
    assert response.status == "tool_result"
    assert "18:00: Review CNNs (Computer Vision), 50 min estimated, pending" in response.message
    assert "19:00: Review CNNs (Computer Vision), 50 min estimated, pending" in response.message


@pytest.mark.anyio
async def test_whatsapp_completion_requires_confirmation_and_records_only_explicit_actual_minutes():
    whatsapp, identity, repo, now = await _session_agent_fixture()
    now[0] = datetime(2030, 5, 1, 14, 30, tzinfo=timezone.utc)  # 20:00 Asia/Kolkata
    request = await whatsapp.handle(
        "I completed my 6 PM Computer Vision session in 35 minutes.",
        identity=identity, source_message_id="session-complete-request",
    )
    assert request.status == "confirmation_required"
    assert "Review CNNs" in request.message
    assert "Computer Vision" in request.message
    assert "record 35 minutes of actual study time" in request.message
    assert repo.doc["current"]["sessions"][0]["state"] == "pending"

    confirmed = await whatsapp.handle("CONFIRM", identity=identity, source_message_id="session-complete-confirm")
    assert confirmed.tool_status == "success"
    assert "marked completed" in confirmed.message
    assert "35 minutes" in confirmed.message
    completed = repo.doc["current"]["sessions"][0]
    assert completed["state"] == "completed"
    assert completed["actual_completed_minutes"] == 35
    assert len(repo.doc["applied_session_operations"]) == 1

    class Students:
        async def get_student_by_id(self, _student_id):
            return {"timezone": "Asia/Kolkata"}

    class Academics:
        async def list(self, *_args, **_kwargs):
            return []

    progress = await StudentProgressService(
        Students(), Academics(), repo, clock=lambda: now[0],
    ).report(STUDENT, "daily", include_recommendations=False)
    assert progress.actual_logged_study_minutes == 35
    assert progress.completed_sessions == 1

    repo.doc["history"] = [{"sessions": [dict(
        completed, session_id="historical-completed-session", planned_duration_minutes=50,
        actual_completed_minutes=40,
    )]}]

    class NoMemory:
        async def list_facts(self, *_args, **_kwargs):
            return []

    class NoRecommendations:
        async def generate(self, *_args, **_kwargs):
            return []

    adaptive = AdaptiveSchedulingService(
        StudyPlanningService(repo, FakeContext(context(tasks=[record(
            "Review CNNs", due=date(2030, 5, 3), minutes=100, source="session-task-cv",
            subject="Computer Vision",
        )], subjects=["Computer Vision"])), clock=lambda: now[0]),
        repo, NoMemory(), NoRecommendations(), minimum_session_samples=2, clock=lambda: now[0],
    )
    adaptive_preview = await adaptive.preview(
        STUDENT, period="daily", start_date=date(2030, 5, 1), available_minutes=90,
        subjects=["Computer Vision"], preferences={"study_start": "18:00", "study_end": "22:00"},
    )
    assert adaptive_preview.plan.adaptive_mode == "adapted"
    assert any(item.kind == "session_duration" for item in adaptive_preview.plan.adaptive_adjustments)

    replay = await whatsapp.handle("CONFIRM", identity=identity, source_message_id="session-complete-confirm")
    assert replay.message == confirmed.message
    assert len(repo.doc["applied_session_operations"]) == 1


@pytest.mark.anyio
async def test_completion_without_duration_keeps_actual_duration_unknown():
    whatsapp, identity, repo, now = await _session_agent_fixture()
    now[0] = datetime(2030, 5, 1, 14, 30, tzinfo=timezone.utc)
    request = await whatsapp.handle("I completed my 6 PM Computer Vision session", identity=identity)
    assert request.status == "confirmation_required"
    assert "actual minutes" not in request.message
    await whatsapp.handle("CONFIRM", identity=identity)
    assert repo.doc["current"]["sessions"][0]["state"] == "completed"
    assert repo.doc["current"]["sessions"][0]["actual_completed_minutes"] is None


@pytest.mark.anyio
async def test_skip_next_session_is_confirmed_and_does_not_invent_actual_duration():
    whatsapp, identity, repo, _now = await _session_agent_fixture()
    request = await whatsapp.handle("Skip my next study session", identity=identity)
    assert request.status == "confirmation_required"
    assert "skip" in request.message
    assert "18:00" in request.message
    assert repo.doc["current"]["sessions"][0]["state"] == "pending"

    confirmed = await whatsapp.handle("CONFIRM", identity=identity)
    assert confirmed.tool_status == "success"
    first = repo.doc["current"]["sessions"][0]
    assert first["state"] == "skipped"
    assert first["actual_completed_minutes"] is None


@pytest.mark.anyio
async def test_session_completion_asks_when_reference_matches_multiple_sessions():
    whatsapp, identity, repo, _now = await _session_agent_fixture()
    response = await whatsapp.handle("I completed my study session", identity=identity)
    assert response.status == "clarification"
    assert "multiple matching sessions" in response.message
    assert repo.doc["current"]["sessions"][0]["state"] == "pending"


@pytest.mark.anyio
async def test_unverified_identity_cannot_view_or_update_study_sessions():
    whatsapp, identity, repo, _now = await _session_agent_fixture()
    unverified = AgentIdentityContext(scope_key=identity.scope_key, verified=False)
    response = await whatsapp.handle("Show my study sessions for today", identity=unverified)
    assert response.status == "unauthorized"
    assert repo.doc["current"]["sessions"][0]["state"] == "pending"

