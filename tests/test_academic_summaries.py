"""Offline synthetic tests for Phase 6C/6D reports and scheduled summary jobs."""

import asyncio
from datetime import date, datetime, time, timedelta, timezone
from types import SimpleNamespace

import pytest
from bson import ObjectId

from app.config import Settings
from app.database.academic_summary_repository import AcademicSummaryRepository
from app.database.reminder_repository import ReminderRepository, SchedulerJobRepository
from app.schemas.academic import AcademicRecordResponse, ExamResponse
from app.schemas.academic_summary import AcademicSummaryPreferences, DailyAcademicBriefing
from app.schemas.ai_agent import StudentAgentContext, StudyPreferences
from app.schemas.study_plan import PlannedSession
from app.schemas.whatsapp_outgoing_message import WhatsAppOutgoingMessage
from app.services.academic_summary_service import AcademicSummaryService
from app.services.academic_summary_service import _daily_source_digest, _summary_source_digest
from app.services.whatsapp_outgoing_message_service import _inside_delivery_window


OWNER = ObjectId()
NOW = datetime(2035, 2, 12, 4, 30, tzinfo=timezone.utc)  # Monday 10:00 in Asia/Kolkata


def record(record_id, *, due=date(2035, 2, 12), status="pending", completed_at=None, kind="task", title=None):
    return AcademicRecordResponse(id=record_id, student_id=str(OWNER), record_type=kind,
        title=title or f"Synthetic {record_id}", description=None, subject="Synthetic AI", due_date=due,
        due_time=None, estimated_study_minutes=60, priority="high", status=status,
        created_at=NOW - timedelta(days=20), updated_at=NOW, completed_at=completed_at, is_deleted=False)


def session(session_id, *, starts, state="completed", actual=45, completed_at=None, subject="Synthetic AI"):
    return {"session_id": session_id, "source_record_id": f"src-{session_id}", "source_type": "task",
        "source_title": f"Synthetic {session_id}", "subject": subject, "starts_at": starts.isoformat(),
        "planned_duration_minutes": 60, "state": state, "actual_completed_minutes": actual,
        "completed_at": completed_at.isoformat() if completed_at else None,
        "priority_score": 70, "priority_explanation": "deadline urgency",
        "duration_is_estimated": True}


class Students:
    async def get_student_by_id(self, _owner):
        return {"_id": OWNER, "timezone": "Asia/Kolkata", "phone_number": "+15551234567", "subjects": ["Synthetic AI"]}


class Academics:
    def __init__(self, rows=None): self.rows = rows or {"task": [], "assignment": []}
    async def list(self, _student, kind, **_kwargs): return self.rows.get(kind, [])


class Exams:
    def __init__(self, rows=None): self.rows = rows or []
    async def list(self, _student, **_kwargs): return self.rows


class Plans:
    def __init__(self, docs=None, daily=None): self.docs = docs or []; self.daily = daily; self.get_calls = []
    async def list_for_student(self, _student): return self.docs
    async def get(self, _student, period, start):
        self.get_calls.append((period, start))
        return self.daily if period == "daily" and start == date(2035, 2, 12) else None


class ReminderPreferences:
    def __init__(self, value=None): self.value = value
    async def get_preferences(self, _student): return self.value
    async def set_preferences(self, _student, values):
        self.value = {**values, "student_id": OWNER, "updated_at": NOW}
        return self.value


class SummaryRepo:
    def __init__(self): self.rows = {}
    async def create_once(self, document):
        key = (document["student_id"], document["summary_type"], document["period_start"])
        if key in self.rows: return self.rows[key], False
        self.rows[key] = dict(document)
        return self.rows[key], True
    async def get(self, student_id, summary_id):
        return next((d for d in self.rows.values() if str(d["student_id"]) == student_id and d["summary_id"] == summary_id), None)
    async def set_status(self, student_id, summary_id, status, reason=None):
        row = await self.get(student_id, summary_id)
        if row: row.update(status=status, suppression_reason=reason)


class Jobs:
    def __init__(self): self.scheduled = []; self.completed = []
    async def upsert_summary(self, **kwargs): self.scheduled.append(kwargs)
    async def cancel_summary_jobs(self, *_args, **_kwargs): return 0
    async def complete(self, job_id, token, *, now): self.completed.append((job_id, token))


class Contexts:
    def __init__(self, daily_minutes=90):
        self.context = StudentAgentContext(student_id=str(OWNER), subjects=["Synthetic AI"], timezone="Asia/Kolkata",
            study_preferences=StudyPreferences(study_start="08:00", study_end="20:00", daily_study_minutes=daily_minutes))
    async def get_context(self, _student): return self.context


class Planner:
    def __init__(self, daily_minutes=90): self.context_provider = Contexts(daily_minutes); self.preview_calls = 0
    async def ranked_priorities(self, _student, _day):
        return [{"source_id": "task-1", "title": "Synthetic task-1", "subject": "Synthetic AI", "score": 88,
                 "explanation": "deadline proximity 85/100"}]
    async def preview(self, _student, **kwargs):
        self.preview_calls += 1
        starts = datetime.combine(kwargs["start_date"], time(11), timezone.utc)
        proposed = PlannedSession(session_id="proposed-1", source_record_id="task-1", source_type="task",
            source_title="Synthetic task-1", subject="Synthetic AI", starts_at=starts,
            planned_duration_minutes=45, priority_score=88, priority_explanation="deadline urgency")
        return SimpleNamespace(plan=SimpleNamespace(sessions=[proposed]))


def service(*, rows=None, exams=None, docs=None, daily=None, prefs=None, daily_minutes=90, summaries=None, jobs=None,
            recommendations=None):
    return AcademicSummaryService(Students(), Academics(rows), Exams(exams), Plans(docs, daily), Planner(daily_minutes),
        summaries or SummaryRepo(), prefs or ReminderPreferences(), jobs or Jobs(), config=Settings(_env_file=None),
        recommendations=recommendations,
        clock=lambda: NOW)


@pytest.mark.anyio
async def test_daily_and_weekly_summaries_include_suggestions_as_unconfirmed_recommendations():
    from app.schemas.adaptive_learning import AcademicRecommendation, RecommendationEvidence
    class Recommendations:
        async def generate(self, _student, *, period):
            return [AcademicRecommendation(recommendation_id=f"rec-{period}", recommendation_type="upcoming_commitment",
                suggested_action="Review a synthetic deadline.", explanation="A recorded deadline is approaching.",
                evidence=[RecommendationEvidence(source_type="academic_record", reference="source-1", detail="Recorded due date.")],
                academic_record_references=["source-1"], generated_at=NOW, urgency_score=70, relevance_score=70, evidence_score=80)]
    svc = service(recommendations=Recommendations())
    daily = await svc.daily_briefing(str(OWNER))
    weekly = await svc.weekly_summary(str(OWNER), date(2035, 2, 5))
    assert daily.recommendations[0].recommendation_id == "rec-daily"
    assert "Recommendations (suggestions only)" in daily.content
    assert weekly.recommendations[0].recommendation_id == "rec-weekly"
    assert "not confirmed actions" in weekly.content
    later_daily = daily.model_copy(update={"recommendations": [daily.recommendations[0].model_copy(
        update={"generated_at": NOW + timedelta(seconds=15)})]})
    later_weekly = weekly.model_copy(update={"recommendations": [weekly.recommendations[0].model_copy(
        update={"generated_at": NOW + timedelta(seconds=15)})]})
    assert _daily_source_digest(later_daily) == daily.source_digest
    assert _summary_source_digest(later_weekly) == weekly.source_digest


@pytest.mark.anyio
async def test_daily_briefing_groups_local_deadlines_and_only_proposes_unsaved_plan():
    rows = {"task": [record("today"), record("late", due=date(2035, 2, 11)),
                      record("soon", due=date(2035, 2, 15)), record("later", due=date(2035, 2, 20)),
                      record("done", status="completed")], "assignment": []}
    exam = ExamResponse(id="exam", student_id=str(OWNER), subject="Synthetic AI", title="Synthetic exam",
        exam_date=date(2035, 2, 18), exam_time=None, syllabus_topics=[], estimated_preparation_minutes=120,
        preparation_status="in_progress", days_remaining=6, created_at=NOW, updated_at=NOW)
    plans = [{"current": {"sessions": [session("today-session", starts=datetime(2035, 2, 12, 3, 0, tzinfo=timezone.utc),
        state="pending", actual=None)]}}]
    svc = service(rows=rows, exams=[exam], docs=plans)
    result = await svc.daily_briefing(str(OWNER))
    assert [x.source_id for x in result.due_today] == ["today"]
    assert [x.source_id for x in result.overdue_work] == ["late"]
    assert [x.source_id for x in result.approaching_deadlines] == ["soon"]
    assert [x.source_id for x in result.upcoming_exams] == ["exam"]
    assert result.sessions_today[0].session_id == "today-session"
    assert result.proposed_sessions[0].session_id == "proposed-1"
    assert "Proposed schedule (not saved)" in result.content
    assert svc.plans.get_calls == [("daily", date(2035, 2, 12))]
    assert svc.planner.preview_calls == 1


@pytest.mark.anyio
async def test_daily_briefing_missing_availability_is_useful_and_does_not_invent_schedule():
    svc = service(rows={"task": [], "assignment": []}, daily_minutes=None)
    svc.planner.ranked_priorities = lambda *_args: asyncio.sleep(0, result=[])
    result = await svc.daily_briefing(str(OWNER))
    assert not result.proposed_sessions
    assert "No academic commitments" in result.content


@pytest.mark.anyio
async def test_confirmed_daily_plan_is_not_replaced_or_previewed():
    saved_plan = {"current": {"sessions": []}}
    svc = service(daily=saved_plan)
    result = await svc.daily_briefing(str(OWNER))
    assert result.confirmed_daily_plan_exists
    assert not result.proposed_sessions
    assert svc.planner.preview_calls == 0


@pytest.mark.anyio
async def test_weekly_summary_counts_period_data_and_separates_planned_from_logged_minutes():
    period_start = date(2035, 2, 5)
    completed_at = datetime(2035, 2, 6, 4, 0, tzinfo=timezone.utc)
    rows = {"task": [record("done-week", due=date(2035, 2, 6), status="completed", completed_at=completed_at),
                     record("open-week", due=date(2035, 2, 8), status="pending"),
                     record("overdue-now", due=date(2035, 2, 1), status="in_progress")],
            "assignment": [record("assignment-done", due=date(2035, 2, 10), status="completed",
                                   completed_at=completed_at, kind="assignment")]}
    docs = [{"current": {"sessions": [
        session("complete", starts=datetime(2035, 2, 6, 4, 30, tzinfo=timezone.utc), actual=42, completed_at=completed_at),
        session("missing", starts=datetime(2035, 2, 7, 4, 30, tzinfo=timezone.utc), actual=None, completed_at=completed_at),
        session("skipped", starts=datetime(2035, 2, 8, 4, 30, tzinfo=timezone.utc), state="skipped", actual=None),
        session("outside", starts=datetime(2035, 2, 12, 4, 30, tzinfo=timezone.utc), actual=30, completed_at=NOW),
    ]}}]
    result = await service(rows=rows, docs=docs).weekly_summary(str(OWNER), period_start)
    assert result.period_start == period_start and result.period_end == date(2035, 2, 11)
    assert result.tasks_completed_during_period == 1 and result.assignments_completed_during_period == 1
    assert result.pending_tasks_now == 2 and result.overdue_tasks_now == 2
    assert result.pending_assignments_now == 0 and result.overdue_assignments_now == 0
    assert result.planned_study_minutes == 180
    assert result.actual_logged_study_minutes == 42
    assert result.completed_sessions_scheduled_in_period == 2
    assert result.skipped_sessions_scheduled_in_period == 1
    assert result.sessions_missing_completion_timestamp == 0
    assert result.sessions_missing_actual_duration == 1
    assert result.completion_rate_numerator == 2 and result.completion_rate_denominator == 3
    assert result.completion_rate_percent == 66.7


@pytest.mark.anyio
async def test_weekly_summary_uses_not_enough_data_for_zero_or_legacy_denominator():
    empty = await service(rows={"task": [], "assignment": []}).weekly_summary(str(OWNER), date(2035, 2, 5))
    assert empty.completion_rate_percent is None
    assert "not enough data" in empty.content
    legacy = record("legacy", due=date(2035, 2, 6), status="completed", completed_at=None)
    result = await service(rows={"task": [legacy], "assignment": []}).weekly_summary(str(OWNER), date(2035, 2, 5))
    assert result.completion_rate_denominator == 1
    assert result.completion_rate_percent is None
    assert not result.completion_rate_data_complete


@pytest.mark.anyio
async def test_summary_preferences_are_opt_in_scoped_and_weekday_local_time_is_respected():
    prefs = ReminderPreferences()
    svc = service(prefs=prefs, jobs=Jobs())
    saved = await svc.set_preferences(str(OWNER), AcademicSummaryPreferences(student_id=str(OWNER),
        daily_briefing_enabled=True, daily_briefing_local_time=time(10), weekly_summary_enabled=True,
        weekly_summary_day=0, weekly_summary_local_time=time(9), timezone="Asia/Kolkata", updated_at=NOW))
    assert saved.daily_briefing_enabled and saved.weekly_summary_enabled
    await svc.reconcile_student(str(OWNER))
    assert len(svc.scheduler_jobs.scheduled) == 2
    assert all(job["job_key"].startswith(("daily_briefing:", "weekly_summary:")) for job in svc.scheduler_jobs.scheduled)
    with pytest.raises(ValueError):
        await svc.set_preferences(str(OWNER), AcademicSummaryPreferences(student_id=str(ObjectId()), updated_at=NOW))


@pytest.mark.anyio
async def test_summary_records_are_owner_scoped_and_outbox_is_not_touched_when_live_delivery_disabled():
    prefs = ReminderPreferences({"student_id": OWNER, "daily_briefing_enabled": True,
        "timezone": "Asia/Kolkata", "updated_at": NOW})
    summaries, jobs = SummaryRepo(), Jobs()
    svc = service(rows={"task": [], "assignment": []}, prefs=prefs, summaries=summaries, jobs=jobs)
    job = {"job_id": "j-1", "claim_token": "lease", "job_type": "daily_briefing",
           "summary_type": "daily_briefing", "period_start": "2035-02-12", "student_id": OWNER,
               "due_at": datetime(2035, 2, 12, 2, 30, tzinfo=timezone.utc)}

    class Outbox:
        async def queue_scheduled_summary(self, *_args): raise AssertionError("live-disabled summary must not queue")
    class Links:
        async def find_by_student_and_scope(self, *_args, **_kwargs): return []
    class RecipientPreferences:
        async def is_opted_out(self, *_args): return False

    result = await svc.dispatch_job(job, jobs, Outbox(), Links(), RecipientPreferences())
    saved = next(iter(summaries.rows.values()))
    assert result == "suppressed"
    assert saved["status"] == "suppressed"
    assert saved["suppression_reason"] == "live_delivery_disabled_or_incomplete"
    assert jobs.completed == [("j-1", "lease")]


@pytest.mark.anyio
async def test_stale_daily_summary_fails_freshness_check_after_academic_change():
    rows = {"task": [record("task-1", due=date(2035, 2, 12))], "assignment": []}
    summaries = SummaryRepo()
    svc = service(rows=rows, summaries=summaries)
    initial = await svc.daily_briefing(str(OWNER))
    saved = {"summary_id": "summary-1", "student_id": OWNER, "summary_type": "daily_briefing",
        "period_start": initial.local_date.isoformat(), "period_end": initial.local_date.isoformat(),
        "status": "queued", "source_digest": initial.source_digest, "content": initial.content,
        "snapshot": initial.model_dump(mode="json"), "suppression_reason": None, "created_at": NOW, "updated_at": NOW}
    await summaries.create_once(saved)
    assert await svc.is_current(str(OWNER), "summary-1")
    svc.academics.rows["task"] = [record("task-1", due=date(2035, 2, 13))]
    assert not await svc.is_current(str(OWNER), "summary-1")


@pytest.mark.anyio
async def test_completed_summary_redelivery_after_worker_restart_does_not_queue_again():
    summaries, jobs = SummaryRepo(), Jobs()
    existing = {"summary_id": "summary-delivered", "student_id": OWNER, "summary_type": "daily_briefing",
        "period_start": "2035-02-12", "period_end": "2035-02-12", "status": "delivered",
        "source_digest": "b" * 64, "content": "Synthetic summary", "snapshot": {},
        "suppression_reason": None, "created_at": NOW, "updated_at": NOW}
    summaries.rows[(OWNER, "daily_briefing", "2035-02-12")] = existing
    svc = service(summaries=summaries, jobs=jobs)

    class Outbox:
        async def queue_scheduled_summary(self, *_args): raise AssertionError("delivered summary must not queue again")
    result = await svc.dispatch_job({"job_id": "job-restart", "claim_token": "claim", "job_type": "daily_briefing",
        "summary_type": "daily_briefing", "period_start": "2035-02-12", "student_id": OWNER, "due_at": NOW},
        jobs, Outbox(), object(), object())
    assert result == "delivered"
    assert jobs.completed == [("job-restart", "claim")]


@pytest.mark.anyio
async def test_concurrent_summary_creation_uses_unique_owner_type_period_key():
    class AtomicCollection:
        def __init__(self): self.docs = {}; self.lock = asyncio.Lock()
        async def find_one_and_update(self, query, update, **_kwargs):
            key = (query["student_id"], query["summary_type"], query["period_start"])
            async with self.lock:
                if key not in self.docs:
                    self.docs[key] = dict(update["$setOnInsert"])
                return dict(self.docs[key])
    class DB:
        def __init__(self): self.collection = AtomicCollection()
        def __getitem__(self, _name): return self.collection
    repo = AcademicSummaryRepository(DB())
    base = {"student_id": OWNER, "summary_type": "daily_briefing", "period_start": "2035-02-12",
        "period_end": "2035-02-12", "status": "generated", "source_digest": "c" * 64,
        "content": "Synthetic", "snapshot": {}, "created_at": NOW, "updated_at": NOW}
    first, second = await asyncio.gather(
        repo.create_once({**base, "summary_id": "candidate-a"}),
        repo.create_once({**base, "summary_id": "candidate-b"}),
    )
    assert first[0]["summary_id"] == second[0]["summary_id"]
    assert sum((first[1], second[1])) == 1


@pytest.mark.anyio
async def test_daily_source_digest_ignores_ephemeral_ids_for_unsaved_proposals():
    svc = service(rows={"task": [record("task-1")], "assignment": []})
    counter = {"value": 0}

    async def changing_preview(_student, **kwargs):
        counter["value"] += 1
        proposal = PlannedSession(session_id=f"ephemeral-{counter['value']}", source_record_id="task-1",
            source_type="task", source_title="Synthetic task-1", subject="Synthetic AI",
            starts_at=datetime.combine(kwargs["start_date"], time(11), timezone.utc),
            planned_duration_minutes=45, priority_score=88, priority_explanation="deadline urgency")
        return SimpleNamespace(plan=SimpleNamespace(sessions=[proposal]))

    svc.planner.preview = changing_preview
    first = await svc.daily_briefing(str(OWNER))
    second = await svc.daily_briefing(str(OWNER))
    assert first.proposed_sessions[0].session_id != second.proposed_sessions[0].session_id
    assert first.source_digest == second.source_digest


@pytest.mark.anyio
async def test_daily_schedule_respects_quiet_and_preferred_hours():
    prefs = ReminderPreferences({"student_id": OWNER, "daily_briefing_enabled": True,
        "daily_briefing_local_time": time(3), "weekly_summary_enabled": False,
        "preferred_start": time(8), "preferred_end": time(20), "timezone": "Asia/Kolkata", "updated_at": NOW})
    jobs = Jobs()
    svc = service(prefs=prefs, jobs=jobs)
    await svc.reconcile_student(str(OWNER))
    assert len(jobs.scheduled) == 1
    assert jobs.scheduled[0]["due_at"] == datetime(2035, 2, 12, 2, 30, tzinfo=timezone.utc)


def test_scheduled_summary_outbox_contract_has_summary_provenance_and_no_incoming_id():
    message = WhatsAppOutgoingMessage(source_type="scheduled_notification", source_event_id="summary-1",
        scheduled_summary_id="summary-1", business_account_id="business", receiving_phone_number_id="phone-id",
        recipient_identity_kind="phone_number", recipient_identity_key="+15551234567",
        normalized_destination="+15551234567", requires_verified_identity=True,
        expected_student_id=str(OWNER), message_type="template", template_name="approved_weekly",
        reply_content="Approved summary template route.")
    assert message.source_incoming_message_id is None
    assert message.scheduled_summary_id == "summary-1"
    with pytest.raises(ValueError):
        WhatsAppOutgoingMessage(source_type="scheduled_notification", source_event_id="summary-1",
            scheduled_summary_id="summary-1", scheduled_reminder_id="reminder-1", business_account_id="business",
            receiving_phone_number_id="phone-id", recipient_identity_kind="phone_number",
            recipient_identity_key="+15551234567", normalized_destination="+15551234567",
            message_type="template", template_name="approved_weekly", reply_content="Template route")


def test_summary_repository_declares_unique_owner_type_period_index():
    class Collection:
        def __init__(self): self.calls = []
        async def create_index(self, keys, **kwargs): self.calls.append((keys, kwargs))
    class DB:
        def __init__(self): self.collection = Collection()
        def __getitem__(self, _name): return self.collection
    db = DB()
    asyncio.run(AcademicSummaryRepository(db).ensure_indexes())
    assert db.collection.calls[0][1]["unique"] is True
    assert db.collection.calls[0][1]["name"] == "uq_academic_summary_owner_type_period"


def test_scheduler_repository_uses_owner_period_key_for_summary_jobs():
    class Collection:
        def __init__(self): self.calls = []
        async def update_one(self, query, update, **kwargs):
            self.calls.append((query, update, kwargs))
            return SimpleNamespace(matched_count=0)
    class DB:
        def __init__(self): self.collection = Collection()
        def __getitem__(self, _name): return self.collection
    db = DB()
    asyncio.run(SchedulerJobRepository(db).upsert_summary(job_id="job-1", job_key="daily_briefing:owner:2035-02-12",
        student_id=str(OWNER), summary_type="daily_briefing", period_start="2035-02-12", due_at=NOW, now=NOW))
    query, update, kwargs = db.collection.calls[1]
    assert query == {"job_key": "daily_briefing:owner:2035-02-12"}
    assert update["$setOnInsert"]["job_type"] == "daily_briefing"
    assert update["$setOnInsert"]["student_id"] == OWNER
    assert kwargs["upsert"] is True


def test_outgoing_summary_rechecks_local_quiet_hours():
    prefs = {"timezone": "Asia/Kolkata", "preferred_start": "08:00:00", "preferred_end": "20:00:00",
             "quiet_start": "12:00:00", "quiet_end": "13:00:00"}
    assert not _inside_delivery_window(datetime(2035, 2, 12, 6, 30, tzinfo=timezone.utc), prefs)  # 12:00 local
    assert _inside_delivery_window(datetime(2035, 2, 12, 7, 30, tzinfo=timezone.utc), prefs)  # 13:00 local


def test_preference_repository_serializes_time_only_values_as_bson_safe_iso_text():
    class Collection:
        def __init__(self): self.update = None
        async def find_one_and_update(self, _query, update, **_kwargs):
            self.update = update
            return {"student_id": OWNER, "updated_at": NOW, **update["$set"]}
    class DB:
        def __init__(self): self.collection = Collection()
        def __getitem__(self, _name): return self.collection
    db = DB()
    asyncio.run(ReminderRepository(db).set_preferences(str(OWNER), {"daily_briefing_local_time": time(7, 15),
        "weekly_summary_local_time": time(9, 30)}))
    assert db.collection.update["$set"]["daily_briefing_local_time"] == "07:15:00"
    assert db.collection.update["$set"]["weekly_summary_local_time"] == "09:30:00"

