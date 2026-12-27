from datetime import date, datetime, timedelta, timezone
from types import SimpleNamespace

import pytest
from bson import ObjectId
from pydantic import ValidationError

from app.database.recommendation_feedback_repository import RecommendationFeedbackConflict
from app.database.recommendation_feedback_repository import RecommendationFeedbackRepository
from pymongo.errors import DuplicateKeyError
from app.schemas.adaptive_learning import RecommendationFeedbackInput
from app.schemas.ai_agent import AcademicContextRecord, AgentIdentityContext, StudentAgentContext
from app.schemas.student_memory import StudentMemoryEntry
from app.services.academic_recommendation_service import AcademicRecommendationService
from app.services.adaptive_scheduling_service import AdaptiveSchedulingService
from app.services.study_planning_service import StudyPlanningService


OWNER = "65a000000000000000000011"
NOW = datetime(2035, 2, 12, 4, 30, tzinfo=timezone.utc)


def item(ref, title, kind="assignment", subject="AI", due=date(2035, 2, 12), status="pending", minutes=120):
    return AcademicContextRecord(reference=title, title=title, subject=subject, due_date=due, status=status,
        source_record_id=ref, record_type=kind, estimated_minutes=minutes, priority="medium")


def context(*, tasks=None, assignments=None, exams=None):
    return StudentAgentContext(student_id=OWNER, subjects=["AI", "Math"], timezone="Asia/Kolkata",
        tasks=tasks or [], assignments=assignments or [], exams=exams or [])


def session(sid, *, subject="AI", ratio=1.0, state="completed", when=NOW):
    return {"session_id": sid, "subject": subject, "state": state, "starts_at": when.isoformat(),
        "completed_at": when.isoformat() if state == "completed" else None,
        "planned_duration_minutes": 50, "actual_completed_minutes": round(50 * ratio) if state == "completed" else None,
        "source_record_id": "source-1"}


class ContextProvider:
    def __init__(self, value): self.value = value
    async def get_context(self, owner):
        assert owner == OWNER
        return self.value


class Plans:
    def __init__(self, rows=None): self.rows = rows or []
    async def list_for_student(self, owner, limit=1000):
        assert owner == OWNER
        return self.rows


class Memory:
    def __init__(self, rows=None): self.rows = rows or []
    async def list_facts(self, owner, *, now, limit):
        assert owner == OWNER
        return [row for row in self.rows if row.expires_at is None or row.expires_at > now][:limit]


class Feedback:
    def __init__(self): self.rows = {}; self.saved = []
    async def list_for_student(self, owner, ids):
        assert owner == OWNER
        return {rid: self.rows[rid] for rid in ids if rid in self.rows}
    async def save(self, owner, rid, action, correction, *, expected_version=None):
        assert owner == OWNER
        old = self.rows.get(rid)
        if old and expected_version != old.state_version:
            raise RecommendationFeedbackConflict("stale_feedback_version")
        row = SimpleNamespace(student_id=owner, recommendation_id=rid, action=action,
            correction=correction, state_version=0 if old is None else old.state_version + 1)
        self.rows[rid] = row; self.saved.append(row); return row


class FeedbackCollection:
    def __init__(self): self.rows = {}
    async def find_one(self, selector):
        return next((dict(row) for row in self.rows.values() if all(row.get(k) == v for k, v in selector.items())), None)
    async def insert_one(self, doc):
        key = (doc["student_id"], doc["recommendation_id"])
        if key in self.rows: raise DuplicateKeyError("duplicate")
        self.rows[key] = dict(doc)
    async def find_one_and_update(self, selector, update, **_kwargs):
        row = await self.find_one(selector)
        if row is None: return None
        key = (row["student_id"], row["recommendation_id"])
        row.update(update["$set"])
        row["state_version"] += update["$inc"]["state_version"]
        self.rows[key] = row
        return dict(row)


class FeedbackDatabase:
    def __init__(self): self.collection = FeedbackCollection()
    def __getitem__(self, _name): return self.collection


class Progress:
    async def report(self, owner, period, *, include_recommendations=True):
        assert owner == OWNER and include_recommendations is False
        return SimpleNamespace(consistency_days_in_period=7, consistency_active_days=1,
            consistency_percent=14.3,
            completion_rate_denominator=5, completion_rate_percent=40,
            completion_rate_numerator=2)


class Planner:
    session_block_minutes = 50
    def __init__(self, ctx): self.ctx = ctx; self.calls = []
    async def _context(self, owner):
        assert owner == OWNER
        return self.ctx
    async def preview(self, student_id, **kwargs):
        self.calls.append(kwargs)
        from app.schemas.study_plan import StudyPlanPreview, StudyPlanSnapshot
        plan = StudyPlanSnapshot(plan_id="plan", period=kwargs["period"], start_date=kwargs["start_date"],
            plan_version=1, generated_at=NOW, timezone="Asia/Kolkata", sessions=[], source_digest="a"*64)
        return StudyPlanPreview(plan=plan, expected_plan_version=0, expected_state_version=0)
    async def save_preview(self, owner, preview, operation_id): return preview.plan


class EmptyPlanRepository(Plans):
    async def get(self, owner, period, start_date): return None


def fact(kind, value, *, subject=None, duration=None, provenance="explicit_student", ref="synthetic"):
    return StudentMemoryEntry(memory_id=ref, student_id=OWNER, kind=kind, value=value, subject=subject,
        duration_minutes=duration, provenance=provenance, source_reference=ref, confidence=.8 if provenance == "derived_behavior" else None,
        created_at=NOW-timedelta(days=1), updated_at=NOW-timedelta(days=1), expires_at=NOW+timedelta(days=30))


@pytest.mark.anyio
async def test_adaptive_planner_uses_recent_weighted_history_and_deduplicates_versions():
    rows = [session("s1", ratio=1.5), session("s2", ratio=1.5), session("s3", ratio=1.5)]
    plans = Plans([{"current": {"sessions": rows}, "history": [{"sessions": rows}]}])
    planner = Planner(context(assignments=[item("a1", "AI essay")]))
    service = AdaptiveSchedulingService(planner, plans, Memory(), SimpleNamespace(generate=lambda *a, **k: None),
        minimum_session_samples=3, clock=lambda: NOW)
    service.recommendations.generate = _empty_recommendations
    preview = await service.preview(OWNER, period="daily", start_date=date(2035, 2, 12), available_minutes=120,
        subjects=["AI"], preferences={})
    assert preview.plan.adaptive_mode == "adapted"
    assert planner.calls[0]["adaptive_session_block_minutes"] == 60
    assert planner.calls[0]["adaptive_workload_adjustments"] == {"a1": 144}
    assert next(a for a in preview.plan.adaptive_adjustments if a.kind == "session_duration").sample_count == 3


async def _empty_recommendations(*_args, **_kwargs): return []


@pytest.mark.anyio
async def test_adaptive_planner_falls_back_when_below_minimum_and_never_changes_confirmed_plan():
    plans = Plans([{"current": {"sessions": [session("one"), session("two")]}, "history": []}])
    planner = Planner(context(assignments=[item("a1", "AI essay")]))
    service = AdaptiveSchedulingService(planner, plans, Memory(), SimpleNamespace(generate=_empty_recommendations),
        minimum_session_samples=3, clock=lambda: NOW)
    preview = await service.preview(OWNER, period="daily", start_date=date(2035, 2, 12), available_minutes=90,
        subjects=["AI"], preferences={})
    assert preview.plan.adaptive_mode == "baseline"
    assert preview.plan.adaptive_adjustments == []
    assert planner.calls[0]["adaptive_session_block_minutes"] is None
    assert planner.calls[0]["available_minutes"] == 90


@pytest.mark.anyio
async def test_explicit_duration_and_difficult_subject_are_bounded_and_not_ability_claims():
    planner = Planner(context(assignments=[item("a1", "Math worksheet", subject="Math")]))
    memory = Memory([fact("preferred_study_duration", "30 minute sessions", duration=30, ref="duration"),
                     fact("difficult_subject", "Student-declared", subject="Math", ref="difficulty")])
    service = AdaptiveSchedulingService(planner, Plans([]), memory,
        SimpleNamespace(generate=_empty_recommendations), clock=lambda: NOW)
    preview = await service.preview(OWNER, period="daily", start_date=date(2035, 2, 12), available_minutes=120,
        subjects=["Math"], preferences={})
    assert planner.calls[0]["adaptive_session_block_minutes"] == 40
    assert planner.calls[0]["priority_overrides"]["Math worksheet"] == "high"
    assert any(row.kind == "subject_allocation" for row in preview.plan.adaptive_adjustments)


@pytest.mark.anyio
async def test_adaptive_fallback_preserves_base_planner_time_and_nonoverlap_constraints():
    ctx = context(assignments=[item("a1", "AI essay", due=date(2035, 2, 13), minutes=180)])
    repository = EmptyPlanRepository([])
    base = StudyPlanningService(repository, ContextProvider(ctx), clock=lambda: NOW,
                                session_block_minutes=50, break_minutes=10)
    adaptive = AdaptiveSchedulingService(base, repository, Memory(),
        SimpleNamespace(generate=_empty_recommendations), clock=lambda: NOW)
    preview = await adaptive.preview(OWNER, period="daily", start_date=date(2035, 2, 12),
        available_minutes=100, subjects=["AI"], preferences={"study_start": "08:00", "study_end": "20:00"})
    sessions = preview.plan.sessions
    assert sessions and all(row.starts_at >= NOW for row in sessions)
    assert sum(row.planned_duration_minutes for row in sessions) <= 100
    for earlier, later in zip(sessions, sessions[1:]):
        assert earlier.starts_at + timedelta(minutes=earlier.planned_duration_minutes) <= later.starts_at


@pytest.mark.anyio
async def test_recommendations_rank_deadlines_and_explicit_difficulty_with_evidence():
    ctx = context(assignments=[item("a1", "AI essay", due=date(2035, 2, 12))],
                  exams=[item("e1", "Math exam", "exam", "Math", date(2035, 2, 14))])
    memory = Memory([fact("difficult_subject", "Student says difficult", subject="Math", ref="memory-math")])
    feedback = Feedback()
    service = AcademicRecommendationService(ContextProvider(ctx), Plans([]), Progress(), memory, feedback,
        minimum_completion_samples=5, clock=lambda: NOW)
    rows = await service.generate(OWNER)
    assert rows[0].recommendation_type == "urgent_assignment"
    assert all(row.evidence for row in rows)
    assert all(row.academic_record_references for row in rows
               if any(ev.source_type == "academic_record" for ev in row.evidence))
    assert any(row.recommendation_type == "difficult_subject" for row in rows)
    assert any(row.recommendation_type == "study_consistency" for row in rows)
    assert any(row.recommendation_type == "realistic_workload" for row in rows)


@pytest.mark.anyio
async def test_recommendation_feedback_is_validated_owner_scoped_and_used_to_suppress_repeat():
    ctx = context(assignments=[item("a1", "AI essay")])
    feedback = Feedback()
    service = AcademicRecommendationService(ContextProvider(ctx), Plans([]), Progress(), Memory(), feedback,
        clock=lambda: NOW)
    initial = await service.generate(OWNER)
    target = initial[0]
    saved = await service.feedback(AgentIdentityContext(scope_key="test", verified=True, student_id=OWNER),
        RecommendationFeedbackInput(recommendation_id=target.recommendation_id, action="dismissed"))
    assert saved.action == "dismissed"
    assert all(row.recommendation_id != target.recommendation_id for row in await service.generate(OWNER))
    with pytest.raises(PermissionError):
        await service.feedback(AgentIdentityContext(scope_key="test", verified=False),
            RecommendationFeedbackInput(recommendation_id=target.recommendation_id, action="accepted"))
    with pytest.raises(ValidationError):
        RecommendationFeedbackInput(recommendation_id="r", action="corrected")


@pytest.mark.anyio
async def test_mongo_feedback_repository_scopes_owner_and_rejects_stale_concurrent_update():
    repository = RecommendationFeedbackRepository(FeedbackDatabase())
    created = await repository.save(OWNER, "rec-1", "accepted", None)
    assert created.student_id == OWNER and created.state_version == 0
    assert await repository.get("65a000000000000000000012", "rec-1") is None
    updated = await repository.save(OWNER, "rec-1", "corrected", "Prefer a shorter session", expected_version=0)
    assert updated.state_version == 1 and updated.correction == "Prefer a shorter session"
    with pytest.raises(RecommendationFeedbackConflict):
        await repository.save(OWNER, "rec-1", "dismissed", None, expected_version=0)


@pytest.mark.anyio
async def test_recommendation_service_failure_is_not_hidden():
    class BrokenProgress(Progress):
        async def report(self, *_args, **_kwargs): raise ConnectionError("synthetic database failure")
    service = AcademicRecommendationService(ContextProvider(context()), Plans([]), BrokenProgress(), Memory(), Feedback(),
        clock=lambda: NOW)
    with pytest.raises(ConnectionError): await service.generate(OWNER)

