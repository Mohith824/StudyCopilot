"""Offline reminder smoke test and opt-in isolated MongoDB persistence check."""

import argparse
import asyncio
from datetime import datetime, timezone
import sys
from pathlib import Path
from uuid import uuid4

ROOT = Path(__file__).resolve().parents[1]
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

from bson import ObjectId
from pymongo import AsyncMongoClient

from app.config import settings
from app.database.reminder_repository import ReminderRepository, SchedulerJobRepository
from app.schemas.reminder import StoredReminder
from app.services.reminder_service import ReminderService


def report(stage, ok, detail=""):
    print(f"{'PASS' if ok else 'FAIL'} | {stage}" + (f" | {detail}" if detail else ""))


class FakeStudents:
    def __init__(self, owner):
        self.owner = owner

    async def get_student_by_id(self, _owner):
        return {"_id": self.owner, "phone_number": "+15551234567", "timezone": "Asia/Kolkata"}


class FakeStore:
    def __init__(self):
        self.rows = {}

    async def upsert(self, doc):
        key = (doc["student_id"], doc["event_key"])
        if key in self.rows:
            return self.rows[key], False
        self.rows[key] = dict(doc)
        return self.rows[key], True

    async def cancel_obsolete_generated(self, *_args, **_kwargs):
        return 0

    async def get_preferences(self, _student):
        return None


class FakeJobs:
    def __init__(self):
        self.rows = []

    async def upsert_reminder(self, **kwargs):
        self.rows.append(kwargs)


class EmptyRecords:
    async def list(self, *_args, **_kwargs):
        return []


async def offline_smoke():
    now = datetime.now(timezone.utc)
    owner = ObjectId()
    store, jobs = FakeStore(), FakeJobs()
    service = ReminderService(store, FakeStudents(owner), EmptyRecords(), EmptyRecords(),
                              scheduler_jobs=jobs, config=settings, clock=lambda: now)
    reminder = await service.set_custom(str(owner), "Synthetic reminder", now.replace(year=now.year + 1), "smoke-operation")
    assert isinstance(reminder, StoredReminder) and reminder.remind_at.tzinfo is not None
    assert len(jobs.rows) == 1
    report("Synthetic reminder creation and durable job request", True)
    return 0


async def mongo_smoke(database_name, debug):
    if not settings.mongodb_uri:
        report("Database connection", False, "MONGODB_URI is not configured")
        return 1
    if database_name == settings.mongodb_db_name or not any(word in database_name.lower() for word in ("test", "sandbox", "dev")):
        report("Database isolation", False, "choose a distinct database name containing test, sandbox, or dev")
        return 1
    expected = f"USE NON-PRODUCTION DATABASE {database_name}"
    if input(f"Type exactly '{expected}' to continue: ").strip() != expected:
        report("Database confirmation", False, "confirmation did not match")
        return 1

    client = AsyncMongoClient(settings.mongodb_uri, serverSelectionTimeoutMS=15000,
                              connectTimeoutMS=15000, tz_aware=True)
    owner, suffix = ObjectId(), uuid4().hex
    event_key, job_key = f"phase6-smoke:{suffix}", f"phase6-smoke:{suffix}"
    db = client[database_name]
    reminders, jobs = ReminderRepository(db), SchedulerJobRepository(db)
    failed = False
    try:
        try:
            await client.admin.command("ping")
            report("Database connection", True)
        except Exception as exc:
            report("Database connection", False, type(exc).__name__ if debug else "connection unavailable")
            await client.close()
            return 1
        try:
            await reminders.ensure_indexes()
            await jobs.ensure_indexes()
            report("Index initialization", True)
        except Exception as exc:
            report("Index initialization", False, type(exc).__name__ if debug else "index operation failed")
            await client.close()
            return 1
        now = datetime.now(timezone.utc)
        reminder_id = f"rem_{suffix}"
        try:
            saved, created = await reminders.upsert({
                "reminder_id": reminder_id, "student_id": owner, "event_key": event_key,
                "reminder_type": "custom", "source_record_id": None, "source_record_type": "custom",
                "source_due_date": None, "title": "Synthetic reminder", "content": "Synthetic test only.",
                "remind_at": now, "event_at": now, "status": "scheduled", "suppression_reason": None,
                "created_at": now, "updated_at": now,
            })
            assert created and saved["reminder_id"] == reminder_id
            await jobs.upsert_reminder(job_id=f"job_{suffix}", job_key=job_key, reminder_id=reminder_id,
                                       student_id=str(owner), due_at=now, now=now)
            report("Synthetic record creation", True)
        except Exception as exc:
            failed = True
            report("Synthetic record creation", False, type(exc).__name__ if debug else "write failed")
            return 1
        try:
            claimed = await jobs.claim_next(f"smoke-{suffix}", lease_seconds=30, max_attempts=2, now=now)
            assert claimed and claimed["job_key"] == job_key
            report("Atomic scheduler claim", True)
        except Exception as exc:
            failed = True
            report("Atomic scheduler claim", False, type(exc).__name__ if debug else "claim failed")
            return 1
    except Exception as exc:
        failed = True
        report("MongoDB smoke", False, type(exc).__name__ if debug else "operation failed")
        return 1
    finally:
        try:
            await db["student_reminders"].delete_many({"student_id": owner, "event_key": event_key})
            await db["scheduler_jobs"].delete_many({"student_id": owner, "job_key": job_key})
            report("Synthetic data cleanup", True)
        except Exception as exc:
            failed = True
            report("Synthetic data cleanup", False, type(exc).__name__ if debug else "cleanup failed")
        await client.close()
    return int(failed)


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--mongo-test-db", help="explicit isolated test database name")
    parser.add_argument("--debug", action="store_true", help="include sanitized exception categories")
    args = parser.parse_args()
    return asyncio.run(mongo_smoke(args.mongo_test_db, args.debug)) if args.mongo_test_db else asyncio.run(offline_smoke())


if __name__ == "__main__":
    raise SystemExit(main())
