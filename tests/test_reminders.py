"""Offline synthetic tests for reminders, scheduler jobs, and scheduled outbox provenance."""

from datetime import date, datetime, time, timedelta, timezone

import pytest
from bson import ObjectId
from pymongo import ReturnDocument

from app.config import Settings
from app.database.reminder_repository import ReminderRepository, SchedulerJobRepository
from app.database.whatsapp_outgoing_message_repository import WhatsAppOutgoingMessageRepository
from app.schemas.academic import AcademicRecordResponse, ExamResponse
from app.schemas.whatsapp_outgoing_message import WhatsAppOutgoingMessage
from app.schemas.reminder import ReminderPreferences, StoredReminder
from app.services.reminder_service import ReminderService


NOW = datetime(2035, 2, 1, 6, 0, tzinfo=timezone.utc)
OWNER = ObjectId()


def academic(record_id, kind="assignment", due=date(2035, 2, 3), due_time=None):
    return AcademicRecordResponse(id=record_id, student_id=str(OWNER), record_type=kind,
        title="Synthetic project", description=None, subject="Synthetic AI", due_date=due,
        due_time=due_time, estimated_study_minutes=60, priority="high", status="pending",
        created_at=NOW, updated_at=NOW)


class Students:
    async def get_student_by_id(self, _oid):
        return {"_id": OWNER, "phone_number": "+15551234567", "timezone": "Asia/Kolkata",
                "subjects": ["Synthetic AI"], "preferences": {}}


class Academics:
    def __init__(self, task=None, assignment=None):
        self.rows = {"task": task or [], "assignment": assignment or []}

    async def list(self, _student_id, record_type, **kwargs):
        return self.rows.get(record_type, [])


class Exams:
    def __init__(self, rows=None):
        self.rows = rows or []

    async def list(self, _student_id, **kwargs):
        return self.rows


class Plans:
    def __init__(self, rows=None):
        self.rows = rows or []

    async def list_for_student(self, _student_id):
        return self.rows


class ReminderStore:
    def __init__(self):
        self.docs = {}
        self.prefs = {}

    async def upsert(self, doc):
        key = (doc["student_id"], doc["event_key"])
        if key in self.docs:
            old = self.docs[key]
            if old["status"] in {"scheduled", "suppressed", "cancelled", "expired"}:
                old.update({k: v for k, v in doc.items() if k not in {"reminder_id", "created_at", "student_id", "event_key"}})
            return old, False
        self.docs[key] = dict(doc)
        return self.docs[key], True

    async def get_preferences(self, student_id):
        return self.prefs.get(student_id)

    async def set_preferences(self, student_id, values):
        self.prefs[student_id] = {**values, "student_id": ObjectId(student_id), "updated_at": NOW}
        return self.prefs[student_id]

    async def cancel_obsolete_generated(self, *_args, **_kwargs):
        return 0

    async def set_status(self, reminder_id, status, reason):
        row = next(r for r in self.docs.values() if r["reminder_id"] == reminder_id)
        row.update(status=status, suppression_reason=reason)

    async def get(self, student_id, reminder_id):
        return next((r for r in self.docs.values() if r["student_id"] == ObjectId(student_id) and r["reminder_id"] == reminder_id), None)


class Jobs:
    def __init__(self):
        self.jobs = []

    async def upsert_reminder(self, **kwargs):
        self.jobs.append(kwargs)


def service(*, academics=None, exams=None, plans=None, store=None, jobs=None, config=None):
    config = config or Settings(_env_file=None)
    return ReminderService(store or ReminderStore(), Students(), academics or Academics(), exams or Exams(),
                           plans, jobs, config=config, clock=lambda: NOW)


@pytest.mark.anyio
async def test_date_only_assignment_uses_configured_local_notification_time_without_deadline_time():
    store, jobs = ReminderStore(), Jobs()
    record = academic("a-1", due=date(2035, 2, 3), due_time=None)
    svc = service(academics=Academics(assignment=[record]), store=store, jobs=jobs)
    await svc.reconcile_student(str(OWNER), jobs)
    reminder = next(iter(store.docs.values()))
    assert reminder["remind_at"] == datetime(2035, 2, 2, 3, 30, tzinfo=timezone.utc)
    assert reminder["event_at"] is None
    assert len(jobs.jobs) == 1


@pytest.mark.anyio
async def test_reconciliation_after_preferred_reminder_time_schedules_at_next_allowed_time():
    record = academic("a-late", due=date(2035, 2, 2), due_time=None)
    store, jobs = ReminderStore(), Jobs()
    await service(academics=Academics(assignment=[record]), store=store, jobs=jobs).reconcile_student(str(OWNER), jobs)
    reminder = next(iter(store.docs.values()))
    assert reminder["remind_at"] == NOW
    assert reminder["remind_at"] >= NOW


@pytest.mark.anyio
async def test_exam_defaults_create_three_day_and_one_day_reminders():
    exam = ExamResponse(id="exam-1", student_id=str(OWNER), subject="Synthetic AI", title="Final",
        exam_date=date(2035, 2, 8), exam_time=None, syllabus_topics=[], estimated_preparation_minutes=120,
        preparation_status="in_progress", days_remaining=7, created_at=NOW, updated_at=NOW)
    store, jobs = ReminderStore(), Jobs()
    await service(exams=Exams([exam]), store=store, jobs=jobs).reconcile_student(str(OWNER), jobs)
    reminders = sorted(store.docs.values(), key=lambda row: row["remind_at"])
    assert len(reminders) == 2
    assert [row["remind_at"].astimezone(__import__("zoneinfo").ZoneInfo("Asia/Kolkata")).date() for row in reminders] == [date(2035, 2, 5), date(2035, 2, 7)]


@pytest.mark.anyio
async def test_exam_reminder_uses_student_local_wall_clock_as_the_correct_utc_instant():
    exam = ExamResponse(id="exam-clock", student_id=str(OWNER), subject="Synthetic AI", title="Morning final",
        exam_date=date(2035, 2, 5), exam_time=time(10, 0, tzinfo=timezone.utc), timezone="Asia/Kolkata",
        syllabus_topics=[], estimated_preparation_minutes=60, preparation_status="in_progress",
        days_remaining=3, created_at=NOW, updated_at=NOW)
    store, jobs = ReminderStore(), Jobs()
    await service(exams=Exams([exam]), store=store, jobs=jobs).reconcile_student(str(OWNER), jobs)
    rows = sorted(store.docs.values(), key=lambda row: row["remind_at"])
    event = next(row for row in rows if row["event_at"] is not None)
    assert event["event_at"] == datetime(2035, 2, 5, 4, 30, tzinfo=timezone.utc)
    assert rows[0]["remind_at"] == datetime(2035, 2, 2, 4, 30, tzinfo=timezone.utc)


@pytest.mark.anyio
async def test_reconcile_reads_iso_serialized_study_session_timestamps():
    start = datetime(2035, 2, 2, 10, 0, tzinfo=timezone.utc)
    plans = Plans([{"current": {"sessions": [{"session_id": "session-iso", "source_title": "Synthetic study",
        "subject": "Synthetic AI", "starts_at": start.isoformat(), "state": "pending"}]}}])
    store, jobs = ReminderStore(), Jobs()
    await service(plans=plans, store=store, jobs=jobs).reconcile_student(str(OWNER), jobs)
    reminder = next(iter(store.docs.values()))
    assert reminder["remind_at"] == start - timedelta(minutes=15)
    assert reminder["event_at"] == start


@pytest.mark.anyio
async def test_custom_reminder_requires_explicit_future_aware_datetime_and_owner():
    store, jobs = ReminderStore(), Jobs()
    svc = service(store=store, jobs=jobs)
    reminder = await svc.set_custom(str(OWNER), "Synthetic review", NOW + timedelta(hours=2), "confirm-1")
    assert reminder.remind_at == NOW + timedelta(hours=2)
    assert reminder.reminder_type == "custom"
    assert jobs.jobs[0]["due_at"] == reminder.remind_at
    with pytest.raises(ValueError):
        await svc.set_custom(str(OWNER), "bad", datetime(2035, 2, 2), "confirm-2")


@pytest.mark.anyio
async def test_preferences_default_to_opt_out_and_explicit_opt_in_is_owner_scoped():
    store = ReminderStore()
    svc = service(store=store)
    before = await svc._preferences(await Students().get_student_by_id(OWNER))
    assert before.opted_in is False
    from app.schemas.reminder import ReminderPreferences
    pref = ReminderPreferences(student_id=str(OWNER), opted_in=True, timezone="Asia/Kolkata", updated_at=NOW)
    saved = await svc.set_preferences(str(OWNER), pref)
    assert saved.opted_in is True
    with pytest.raises(ValueError):
        await svc.set_preferences(str(OWNER), pref.model_copy(update={"student_id": str(ObjectId())}))


def test_scheduled_outbox_schema_does_not_fabricate_incoming_ids():
    msg = WhatsAppOutgoingMessage(source_type="scheduled_notification", source_event_id="stable-event",
        source_incoming_message_id=None, scheduled_reminder_id="rem-1", business_account_id="business",
        receiving_phone_number_id="phone-id", recipient_identity_kind="phone_number",
        recipient_identity_key="+15551234567", normalized_destination="+15551234567",
        requires_verified_identity=True, expected_student_id=str(OWNER), message_type="template",
        template_name="approved_reminder", reply_content="Template route only")
    assert msg.source_incoming_message_id is None
    assert msg.source_type == "scheduled_notification"


def test_scheduler_repository_uses_atomic_lease_filter_and_unique_job_index():
    class Collection:
        def __init__(self): self.calls = []
        async def create_index(self, keys, **kwargs): self.calls.append(("index", keys, kwargs))
        async def find_one_and_update(self, query, update, **kwargs): self.calls.append(("claim", query, update, kwargs)); return None
    class DB:
        def __init__(self): self.c = Collection()
        def __getitem__(self, _name): return self.c
    import asyncio
    db = DB(); repo = SchedulerJobRepository(db)
    async def run():
        await repo.ensure_indexes()
        await repo.claim_next("worker", lease_seconds=60, max_attempts=5, now=NOW)
    asyncio.run(run())
    assert db.c.calls[0][2]["unique"] is True
    claim = db.c.calls[-1]
    assert claim[1]["status"] == "pending"
    assert claim[2]["$set"]["worker_id"] == "worker"
    assert claim[3]["return_document"] == ReturnDocument.AFTER


def test_mongo_object_ids_and_internal_fields_validate_at_reminder_schema_boundary():
    doc = {"_id": ObjectId(), "reminder_id": "reminder-1", "student_id": OWNER,
        "event_key": "stable-event", "reminder_type": "custom", "source_record_id": None,
        "source_record_type": "custom", "source_due_date": None, "title": "Synthetic",
        "content": "Synthetic only", "remind_at": NOW, "event_at": NOW, "status": "scheduled",
        "suppression_reason": None, "created_at": NOW, "updated_at": NOW,
        "applied_operation_ids": ["internal-op"]}
    model = StoredReminder.model_validate(doc)
    assert model.student_id == str(OWNER)
    assert "applied_operation_ids" not in model.model_dump()
    pref = ReminderPreferences.model_validate({"_id": ObjectId(), "student_id": OWNER,
        "opted_in": True, "timezone": "Asia/Kolkata", "updated_at": NOW})
    assert pref.student_id == str(OWNER)
    with pytest.raises(ValueError):
        ReminderPreferences(student_id=str(OWNER), timezone="not-a-timezone", updated_at=NOW)


@pytest.mark.anyio
async def test_recovered_scheduler_job_does_not_demote_already_queued_reminder():
    store, jobs = ReminderStore(), Jobs()
    store.prefs[str(OWNER)] = {"student_id": OWNER, "opted_in": True, "reminder_types": ["custom"],
        "timezone": "Asia/Kolkata", "preferred_start": time(0), "preferred_end": time(23, 59), "updated_at": NOW}
    svc = service(store=store, jobs=jobs, config=Settings(_env_file=None, whatsapp_business_account_id="biz",
        whatsapp_phone_number_id="phone-id", reminder_template_name="approved"))
    reminder = await svc.set_custom(str(OWNER), "Synthetic", NOW + timedelta(minutes=1), "op-queued")
    row = next(iter(store.docs.values()))
    row["status"] = "queued"
    row["remind_at"] = NOW - timedelta(minutes=1)

    class JobRepo:
        def __init__(self): self.completed = []
        async def complete(self, job_id, token, *, now): self.completed.append((job_id, token))
    class Links:
        async def find_by_student_and_scope(self, *_args, **_kwargs):
            return [{"normalized_sender_phone_number": "+15551234567"}]
    class RecipientPreferences:
        async def is_opted_out(self, *_args): return False
    class Outbox:
        async def queue_scheduled_notification(self, *_args): return False

    job_repo = JobRepo()
    result = await svc.dispatch_due_job({"student_id": OWNER, "reminder_id": reminder.reminder_id,
        "job_id": "job-1", "claim_token": "fresh-claim"}, job_repo, Outbox(), Links(), RecipientPreferences())
    assert result == "already_queued"
    assert row["status"] == "queued"
    assert job_repo.completed == [("job-1", "fresh-claim")]


@pytest.mark.anyio
async def test_source_freshness_rejects_changed_deadline_and_missing_record():
    original = academic("a-1", due=date(2035, 2, 3))
    svc = service(academics=Academics(assignment=[original]))
    assert await svc._source_is_current(str(OWNER), {"reminder_type": "assignment",
        "source_record_type": "assignment", "source_record_id": "a-1", "title": "Synthetic project",
        "source_due_date": "2035-02-03"})
    changed = academic("a-1", due=date(2035, 2, 4))
    svc = service(academics=Academics(assignment=[changed]))
    assert not await svc._source_is_current(str(OWNER), {"reminder_type": "assignment",
        "source_record_type": "assignment", "source_record_id": "a-1", "title": "Synthetic project",
        "source_due_date": "2035-02-03"})


@pytest.mark.anyio
async def test_scheduled_dispatch_requires_verified_link_to_current_student_phone():
    store = ReminderStore()
    store.prefs[str(OWNER)] = {"student_id": OWNER, "opted_in": True,
        "reminder_types": ["custom"], "timezone": "Asia/Kolkata", "preferred_start": time(0),
        "preferred_end": time(23, 59), "updated_at": NOW}
    svc = service(store=store, config=Settings(_env_file=None, whatsapp_business_account_id="biz",
        whatsapp_phone_number_id="phone-id", reminder_template_name="approved_template"))
    reminder = await svc.set_custom(str(OWNER), "Synthetic", NOW + timedelta(minutes=1), "op-link")
    row = next(iter(store.docs.values()))
    row["remind_at"] = NOW - timedelta(minutes=1)

    class CompleteJobs:
        async def complete(self, *_args, **_kwargs): pass
    class Links:
        async def find_by_student_and_scope(self, *_args, **_kwargs):
            return [{"normalized_sender_phone_number": "+15557654321"}]
    class RecipientPreferences:
        async def is_opted_out(self, *_args): return False
    class Outbox:
        async def queue_scheduled_notification(self, *_args): raise AssertionError("must not queue mismatched identity")

    outcome = await svc.dispatch_due_job({"student_id": OWNER, "reminder_id": reminder.reminder_id,
        "job_id": "job-id", "claim_token": "claim"}, CompleteJobs(), Outbox(), Links(), RecipientPreferences())
    assert outcome == "suppressed"
    assert row["status"] == "suppressed"
    assert row["suppression_reason"] == "verified_identity_required"
