"""Synthetic offline and explicitly isolated MongoDB smoke for Phase 7A/7B."""

import argparse
import asyncio
import hashlib
import re
import sys
import traceback
from datetime import datetime, timezone
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

from bson import ObjectId
from pymongo import AsyncMongoClient

from app.config import settings
from app.database.academic_record_repository import AcademicRecordRepository
from app.database.student_memory_repository import StudentMemoryRepository
from app.database.student_repository import StudentRepository
from app.database.study_plan_repository import StudyPlanRepository
from app.schemas.student_memory import StudentMemoryCreate
from app.schemas.academic import AcademicRecordCreate
from app.services.academic_management_service import AcademicManagementService
from app.services.student_memory_service import StudentMemoryService
from app.services.student_progress_service import StudentProgressService
from pydantic import ValidationError


def debug(args, label, ok, exc=None):
    if not args.debug:
        return
    if ok:
        print(f"PASS | {label}")
        return
    category = type(exc).__name__ if exc else "NotRun"
    code = getattr(exc, "code", None) if exc else None
    safe_code = f" code={code}" if isinstance(code, int) else ""
    detail = ""
    if isinstance(exc, ValidationError):
        # Omit input values and context: either can contain student content.
        items = []
        for error in exc.errors(include_url=False, include_context=False, include_input=False)[:3]:
            location = ".".join(str(part) for part in error.get("loc", ()))
            if not location or not re.fullmatch(r"[A-Za-z0-9_.-]{1,120}", location):
                location = "[redacted]"
            error_type = error.get("type", "validation_error")
            if not re.fullmatch(r"[A-Za-z0-9_.-]{1,80}", error_type):
                error_type = "validation_error"
            items.append(f"{location}:{error_type}")
        detail = " validation=" + ",".join(items)
    frames = traceback.extract_tb(exc.__traceback__) if exc and exc.__traceback__ else []
    if frames:
        frame = frames[-1]
        function = frame.name if re.fullmatch(r"[A-Za-z_][A-Za-z0-9_]{0,79}", frame.name) else "unknown"
        detail += f" file={Path(frame.filename).name} function={function} line={frame.lineno}"
    print(f"FAIL | {label} | {category}{safe_code}{detail}")


class OfflineStudents:
    async def get_student_by_id(self, owner):
        return {"_id": owner, "timezone": "UTC"}


class OfflineAcademics:
    async def list(self, *_args, **_kwargs):
        return []


class OfflinePlans:
    async def list_for_student(self, *_args, **_kwargs):
        return []


async def offline(args):
    owner = "65a000000000000000000007"
    now = datetime.now(timezone.utc)
    class Memory:
        def __init__(self): self.rows = {}
        async def create_fact(self, student, entry): self.rows[(student, entry.source_reference)] = entry; return entry
        async def prune_facts(self, *_args, **_kwargs): return None
        async def list_facts(self, student, **_kwargs): return [row for (who, _), row in self.rows.items() if who == student]
        async def correct_fact(self, *_args, **_kwargs): raise NotImplementedError
        async def delete_fact(self, *_args, **_kwargs): return False

    memory = StudentMemoryService(Memory(), clock=lambda: now)
    try:
        await memory.remember(owner, StudentMemoryCreate(kind="learning_preference", value="Synthetic worked examples",
            source_reference="phase7-smoke:preference"))
        debug(args, "Synthetic memory creation", True)
    except Exception as exc:
        debug(args, "Synthetic memory creation", False, exc); return 1
    try:
        recovered = await memory.retrieve(owner)
        assert len(recovered) == 1
        debug(args, "Synthetic memory retrieval", True)
    except Exception as exc:
        debug(args, "Synthetic memory retrieval", False, exc); return 1
    try:
        report = await StudentProgressService(OfflineStudents(), OfflineAcademics(), OfflinePlans(), clock=lambda: now).report(owner, "weekly")
        assert report.completed_tasks == 0 and report.actual_logged_study_minutes is None
        debug(args, "Synthetic progress analytics", True)
    except Exception as exc:
        debug(args, "Synthetic progress analytics", False, exc); return 1
    if not args.debug: print("Offline synthetic memory and progress smoke passed.")
    return 0


async def mongo(args):
    if not args.mongo_test_db:
        return await offline(args)
    name = args.mongo_test_db
    if name == settings.mongodb_db_name or not re.search(r"test|dev|sandbox", name, re.I):
        print("Refusing MongoDB smoke: database name must be isolated and differ from MONGODB_DB_NAME.")
        return 2
    if not settings.mongodb_uri:
        print("MongoDB smoke requires MONGODB_URI.")
        return 2
    expected = f"USE NON-PRODUCTION DATABASE {name}"
    if not args.confirm:
        print("No writes were performed. Re-run with --confirm and enter the exact displayed confirmation.")
        print(expected)
        return 2
    if input(f"Type exactly '{expected}' to continue: ") != expected:
        print("Confirmation did not match; no writes were performed.")
        return 2

    digest = hashlib.sha256(name.encode()).hexdigest()[:24]
    owner = ObjectId(digest)
    client = AsyncMongoClient(settings.mongodb_uri, serverSelectionTimeoutMS=15000, connectTimeoutMS=15000, tz_aware=True)
    db = client[name]
    owns_fixture = False
    students = StudentRepository(db)
    memories = StudentMemoryRepository(db)
    academic_repo = AcademicRecordRepository(db)
    academics = AcademicManagementService(academic_repo, students)
    plans = StudyPlanRepository(db)
    fixture = {"phase7_synthetic": True, "phase7_fixture": "test_student_progress"}
    stages = "Database connection"
    try:
        try:
            await client.admin.command("ping")
            debug(args, stages, True)
        except Exception as exc:
            debug(args, stages, False, exc); return 1
        try:
            await memories.ensure_indexes()
            await academic_repo.ensure_indexes()
            await plans.ensure_indexes()
            debug(args, "Index initialization", True)
        except Exception as exc:
            debug(args, "Index initialization", False, exc); return 1
        try:
            prior = await students.collection.find_one({"_id": owner})
            if prior and not prior.get("phase7_synthetic"):
                raise RuntimeError("stable synthetic owner ID is already occupied")
            if prior:
                await _cleanup(db, owner)
            phone_suffix = str(int(digest[-10:], 16) % 10_000_000_000).zfill(10)
            await students.collection.insert_one({"_id": owner, **fixture, "name": "Synthetic Phase 7 Student",
                "phone_number": "+1555" + phone_suffix, "subjects": ["Synthetic AI"], "timezone": "UTC"})
            owns_fixture = True
            debug(args, "Synthetic fixture creation", True)
        except Exception as exc:
            debug(args, "Synthetic fixture creation", False, exc); return 1
        try:
            memory = StudentMemoryService(memories)
            await memory.remember(str(owner), StudentMemoryCreate(kind="learning_preference", value="Synthetic examples",
                source_reference="phase7-smoke:synthetic-preference"))
            debug(args, "Persistent memory creation", True)
        except Exception as exc:
            debug(args, "Persistent memory creation", False, exc); return 1
        try:
            assert len(await memory.retrieve(str(owner))) == 1
            debug(args, "Persistent memory retrieval", True)
        except Exception as exc:
            debug(args, "Persistent memory retrieval", False, exc); return 1
        try:
            await academics.create(str(owner), "task", AcademicRecordCreate(
                title="Synthetic progress task", subject="Synthetic AI"), "phase7-smoke-operation")
            report = await StudentProgressService(students, academics, plans).report(str(owner), "weekly")
            assert report.pending_tasks == 1
            debug(args, "Progress generation", True)
        except Exception as exc:
            debug(args, "Progress generation", False, exc); return 1
        return 0
    finally:
        if owns_fixture:
            try:
                await _cleanup(db, owner)
                debug(args, "Owner-scoped synthetic cleanup", True)
            except Exception as exc:
                debug(args, "Owner-scoped synthetic cleanup", False, exc)
        await client.close()


async def _cleanup(db, owner):
    await db["student_agent_memory"].delete_many({"student_id": owner})
    await db["student_memory_facts"].delete_many({"student_id": owner})
    await db["academic_records"].delete_many({"student_id": owner, "operation_id": "phase7-smoke-operation"})
    await db["study_plans"].delete_many({"student_id": owner, "phase7_synthetic": True})
    await db["students"].delete_one({"_id": owner, "phase7_synthetic": True, "phase7_fixture": "test_student_progress"})


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--mongo-test-db", help="explicit isolated test database name")
    parser.add_argument("--confirm", action="store_true", help="allow exact interactive database confirmation")
    parser.add_argument("--debug", action="store_true", help="print sanitized stage diagnostics")
    args = parser.parse_args()
    raise SystemExit(asyncio.run(mongo(args)))


if __name__ == "__main__":
    main()
