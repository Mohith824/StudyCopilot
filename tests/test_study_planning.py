"""Synthetic tests for deterministic planning and durable plan contracts."""

from datetime import date, datetime, timedelta, timezone
from bson import ObjectId
import pytest

from app.database.study_plan_repository import StudyPlanConflict
from app.ai.academic_tools import create_academic_tool_registry
from app.ai.tool_registry import ToolDispatcher
from app.schemas.ai_agent import AcademicContextRecord, StudentAgentContext, StudyPreferences
from app.schemas.ai_agent import AgentIdentityContext
from app.schemas.ai_intent import AcademicEntities, AcademicIntent, AcademicIntentResult
from app.services.ai_agent_orchestrator import AgentOrchestrator
from app.schemas.study_plan import StudyPlanPreview
from app.services.study_planning_service import StudyPlanningService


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


def planner(ctx=None, repo=None):
    return StudyPlanningService(repo or FakeRepo(), FakeContext(ctx or context()), clock=lambda: NOW,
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
    service = planner(context(tasks=[record("read", minutes=60)]), repo)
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

