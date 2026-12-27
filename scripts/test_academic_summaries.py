"""Synthetic daily/weekly summary smoke and opt-in isolated MongoDB persistence check."""

import argparse
import asyncio
from datetime import date, datetime, time, timezone
import sys
from pathlib import Path
from uuid import uuid4

ROOT = Path(__file__).resolve().parents[1]
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

from bson import ObjectId
from pymongo import AsyncMongoClient

from app.config import settings
from app.database.academic_summary_repository import AcademicSummaryRepository
from app.database.reminder_repository import SchedulerJobRepository
from app.schemas.academic import AcademicRecordResponse
from app.schemas.ai_agent import StudentAgentContext, StudyPreferences
from app.schemas.study_plan import PlannedSession
from app.config import Settings
from app.services.academic_summary_service import AcademicSummaryService


NOW = datetime(2035, 2, 12, 4, 30, tzinfo=timezone.utc)


def report(label, passed, detail=""):
    print(f"{'PASS' if passed else 'FAIL'} | {label}" + (f" | {detail}" if detail else ""))


class Students:
    def __init__(self, owner): self.owner = owner
    async def get_student_by_id(self, _owner):
        return {"_id": self.owner, "timezone": "Asia/Kolkata", "phone_number": "+15551234567", "subjects": ["Synthetic AI"]}


class Academics:
    def __init__(self, owner):
        self.row = AcademicRecordResponse(id="synthetic-task-1", student_id=str(owner), record_type="task",
            title="Synthetic review", description=None, subject="Synthetic AI", due_date=date(2035, 2, 12),
            due_time=None, estimated_study_minutes=60, priority="high", status="pending",
            created_at=NOW, updated_at=NOW)
    async def list(self, _student, kind, **_kwargs): return [self.row] if kind == "task" else []


class Exams:
    async def list(self, *_args, **_kwargs): return []


class Plans:
    async def list_for_student(self, _student): return []
    async def get(self, *_args): return None


class Planner:
    def __init__(self, owner):
        self.context_provider = self
        self.context = StudentAgentContext(student_id=str(owner), subjects=["Synthetic AI"], timezone="Asia/Kolkata",
            study_preferences=StudyPreferences(study_start="08:00", study_end="20:00", daily_study_minutes=60))
    async def get_context(self, _student): return self.context
    async def ranked_priorities(self, _student, _day):
        return [{"source_id": "synthetic-task-1", "title": "Synthetic review", "subject": "Synthetic AI",
                 "score": 85.0, "explanation": "deadline proximity and explicit priority"}]
    async def preview(self, _student, **_kwargs):
        session = PlannedSession(session_id="synthetic-proposal", source_record_id="synthetic-task-1",
            source_type="task", source_title="Synthetic review", subject="Synthetic AI",
            starts_at=datetime(2035, 2, 12, 4, 0, tzinfo=timezone.utc), planned_duration_minutes=45,
            priority_score=85, priority_explanation="deadline proximity")
        return type("Preview", (), {"plan": type("Plan", (), {"sessions": [session]})()})()


class EmptyPreferences:
    async def get_preferences(self, _student): return None


class EmptyJobs:
    async def upsert_summary(self, **_kwargs): pass
    async def cancel_summary_jobs(self, *_args, **_kwargs): return 0
    async def complete(self, *_args, **_kwargs): pass


class EmptySummaryRepo:
    async def create_once(self, document): return document, True
    async def get(self, *_args): return None
    async def set_status(self, *_args, **_kwargs): pass


def make_service(owner, config=settings):
    return AcademicSummaryService(Students(owner), Academics(owner), Exams(), Plans(), Planner(owner),
        EmptySummaryRepo(), EmptyPreferences(), EmptyJobs(), config=config, clock=lambda: NOW)


async def offline_smoke():
    owner = ObjectId()
    service = make_service(owner)
    daily = await service.daily_briefing(str(owner))
    weekly = await service.weekly_summary(str(owner), date(2035, 2, 5))
    checks = {
        "daily local date and due item": daily.local_date == date(2035, 2, 12) and len(daily.due_today) == 1,
        "proposed plan remains unsaved": not daily.confirmed_daily_plan_exists and "Proposed schedule (not saved)" in daily.content,
        "weekly report period": weekly.period_start == date(2035, 2, 5) and weekly.period_end == date(2035, 2, 11),
        "zero denominator is not reported as a rate": weekly.completion_rate_percent is None,
    }
    for name, ok in checks.items(): report(name, ok)
    class NeverSend:
        async def queue_scheduled_summary(self, *_args):
            raise AssertionError("offline smoke cannot queue real or mocked delivery")
    safe_service = make_service(owner, Settings(_env_file=None))
    suppressed = await safe_service.dispatch_job({"job_id": "offline-job", "claim_token": "offline-claim",
        "job_type": "daily_briefing", "summary_type": "daily_briefing", "period_start": "2035-02-12",
        "student_id": owner, "due_at": NOW}, safe_service.scheduler_jobs, NeverSend(), None, None)
    checks["live delivery disabled and no sender invoked"] = suppressed == "suppressed"
    report("live delivery disabled and no sender invoked", checks["live delivery disabled and no sender invoked"])
    return 0 if all(checks.values()) else 1


async def mongo_smoke(database_name, debug):
    if not settings.mongodb_uri:
        report("database connection", False, "MONGODB_URI is not configured")
        return 1
    if database_name == settings.mongodb_db_name or not any(tag in database_name.casefold() for tag in ("test", "sandbox", "dev")):
        report("database isolation", False, "select a separate test, sandbox, or dev database")
        return 1
    confirmation = f"USE NON-PRODUCTION DATABASE {database_name}"
    if input(f"Type exactly '{confirmation}' to continue: ").strip() != confirmation:
        report("database confirmation", False, "confirmation did not match")
        return 1

    client = AsyncMongoClient(settings.mongodb_uri, serverSelectionTimeoutMS=15000,
                              connectTimeoutMS=15000, tz_aware=True)
    owner = ObjectId()
    run_id = uuid4().hex
    summary_id = f"smoke_{run_id}"
    summary_type = "weekly_summary"
    period = "2035-02-05"
    job_key = f"academic-summary-smoke:{owner}:{period}:{run_id}"
    db = client[database_name]
    summaries, jobs = AcademicSummaryRepository(db), SchedulerJobRepository(db)
    try:
        try:
            await client.admin.command("ping")
            report("database connection", True)
        except Exception as exc:
            report("database connection", False, type(exc).__name__ if debug else "connection unavailable")
            return 1
        try:
            await summaries.ensure_indexes()
            await jobs.ensure_indexes()
            report("index initialization", True)
        except Exception as exc:
            report("index initialization", False, type(exc).__name__ if debug else "index operation failed")
            return 1
        now = datetime.now(timezone.utc)
        try:
            saved, created = await summaries.create_once({
                "summary_id": summary_id, "student_id": owner, "summary_type": summary_type,
                "period_start": period, "period_end": "2035-02-11", "status": "generated",
                "source_digest": "a" * 64, "content": "Synthetic summary only.", "snapshot": {"synthetic": True},
                "suppression_reason": None, "created_at": now, "updated_at": now,
            })
            assert created and saved["summary_id"] == summary_id
            await jobs.upsert_summary(job_id=f"smokejob_{run_id}", job_key=job_key, student_id=str(owner),
                summary_type=summary_type, period_start=period, due_at=now, now=now)
            report("synthetic summary and scheduler record", True)
            found = await summaries.get_period(str(owner), summary_type, date.fromisoformat(period))
            assert found and found["summary_id"] == summary_id
            report("owner-scoped retrieval", True)
        except Exception as exc:
            report("synthetic persistence", False, type(exc).__name__ if debug else "persistence operation failed")
            return 1
        return 0
    finally:
        try:
            await db["academic_summaries"].delete_many({"student_id": owner, "summary_id": summary_id})
            await db["scheduler_jobs"].delete_many({"student_id": owner, "job_key": job_key})
            report("owner-scoped synthetic cleanup", True)
        except Exception as exc:
            report("owner-scoped synthetic cleanup", False, type(exc).__name__ if debug else "cleanup failed")
        await client.close()


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--mongo-test-db", help="explicit isolated MongoDB test database")
    parser.add_argument("--debug", action="store_true", help="show sanitized exception category")
    args = parser.parse_args()
    return asyncio.run(mongo_smoke(args.mongo_test_db, args.debug)) if args.mongo_test_db else asyncio.run(offline_smoke())


if __name__ == "__main__":
    raise SystemExit(main())
