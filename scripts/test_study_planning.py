"""Offline-first study planning smoke with an explicit isolated MongoDB opt-in."""

import argparse
import asyncio
from datetime import date, datetime, timezone
import os
from pathlib import Path
import re
import sys
import traceback
from uuid import uuid4

ROOT = Path(__file__).resolve().parents[1]
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

from bson import ObjectId
from app.database.study_plan_repository import StudyPlanRepository
from app.database.study_plan_repository import StudyPlanConflict
from app.schemas.ai_agent import AcademicContextRecord, StudentAgentContext, StudyPreferences
from app.services.study_planning_service import StudyPlanningService


def sanitized_error(exc):
    """Return a short diagnostic without connection strings or credential values."""
    from pymongo.errors import OperationFailure, PyMongoError, ServerSelectionTimeoutError

    category = type(exc).__name__
    if isinstance(exc, ServerSelectionTimeoutError):
        details = "server selection timed out (configured timeout: 15000 ms)"
    elif isinstance(exc, OperationFailure):
        code = getattr(exc, "code", None)
        code_name = getattr(exc, "code_name", None)
        details = f"MongoDB operation rejected (code {code})" if isinstance(code, int) else "MongoDB operation rejected"
        if isinstance(code_name, str) and re.fullmatch(r"[A-Za-z0-9_]{1,64}", code_name):
            details += f"; code name {code_name}"
    elif isinstance(exc, PyMongoError):
        code = getattr(exc, "code", None)
        details = f"MongoDB driver failure (code {code})" if isinstance(code, int) else "MongoDB driver failure"
    elif isinstance(exc, StudyPlanConflict):
        details = f"study plan concurrency or freshness conflict (code {exc.code})"
    elif isinstance(exc, KeyError):
        key = exc.args[0] if exc.args else None
        details = f"missing dictionary key {key!r}" if isinstance(key, str) and key in _SAFE_MONGO_KEYS else "missing dictionary key [redacted]"
    elif isinstance(exc, (ValueError, TypeError, AssertionError)):
        details = str(exc)
    else:
        details = "MongoDB or service operation raised a sanitized error"
    details = re.sub(r"mongodb(?:\+srv)?://[^\s'\"]+", "mongodb://[redacted]", details, flags=re.IGNORECASE)
    details = re.sub(r"(?i)\b(password|passwd|token|secret|api[_-]?key)\b\s*[:=]\s*[^\s,;]+", r"\1=[redacted]", details)
    details = re.sub(r"[\r\n\t]+", " ", details).strip()[:240]
    return category, details or "no safe detail available"


_SAFE_MONGO_KEYS = {
    "current", "plan", "operation_digest", "plan_version", "state_version",
    "student_id", "period", "start_date", "applied_operations",
    "expected_plan_version", "expected_state_version", "sessions", "history",
    "source_digest", "operation_id", "_id", "plan_id", "applied_session_operations",
    "student_id", "source_record_id", "generated_at", "timezone",
}


def sanitized_location(exc):
    """Expose source location metadata, never frame locals or source text."""
    frames = traceback.extract_tb(exc.__traceback__) if exc.__traceback__ else []
    if not frames:
        return "file=unknown function=unknown line=unknown missing_key=not_available"
    frame = frames[-1]
    filename = Path(frame.filename).name
    function = frame.name if re.fullmatch(r"[A-Za-z_][A-Za-z0-9_]{0,79}", frame.name) else "unknown"
    key = exc.args[0] if isinstance(exc, KeyError) and exc.args else None
    missing_key = repr(key) if isinstance(key, str) and key in _SAFE_MONGO_KEYS else ("[redacted]" if isinstance(exc, KeyError) else "not_applicable")
    return f"file={filename} function={function} line={frame.lineno} missing_key={missing_key}"


def debug_stage(enabled, label, success, exc=None):
    if not enabled:
        return
    if success:
        print(f"PASS | {label}")
        return
    category, details = sanitized_error(exc) if exc is not None else ("NotRun", "stage was not reached")
    location = f" | {sanitized_location(exc)}" if exc is not None else ""
    print(f"FAIL | {label} | {category}: {details}{location}")


class ContextFixture:
    def __init__(self, student_id):
        self.student_id = student_id
        # Context is fetched once for preview and again before persistence. Keep the
        # synthetic source identity stable, as a real Mongo-backed academic record is.
        self.source_record_id = str(ObjectId())

    async def get_context(self, student_id):
        assert student_id == self.student_id
        return StudentAgentContext(
            student_id=student_id, subjects=["Synthetic AI"], timezone="UTC",
            study_preferences=StudyPreferences(study_start="08:00", study_end="20:00", daily_study_minutes=90),
            tasks=[AcademicContextRecord(
                reference="Synthetic reading", title="Synthetic reading", subject="Synthetic AI",
                due_date=date(2035, 1, 3), status="pending", source_record_id=self.source_record_id,
                record_type="task", estimated_minutes=120, priority="high",
            )],
        )


class MemoryPlanRepository:
    def __init__(self):
        self.document = None

    async def get(self, student_id, period, start_date):
        return self.document

    async def save_preview(self, student_id, preview, operation_id):
        self.document = {"current": preview["plan"]}
        return self.document


async def offline_smoke():
    student_id = str(ObjectId())
    service = StudyPlanningService(MemoryPlanRepository(), ContextFixture(student_id),
                                   clock=lambda: datetime(2035, 1, 1, 7, tzinfo=timezone.utc))
    preview = await service.preview(student_id, period="weekly", start_date=date(2035, 1, 1),
                                    available_minutes=90, subjects=["Synthetic AI"],
                                    preferences={"study_start": "08:00", "study_end": "20:00"})
    checks = {
        "deterministic_preview_created": bool(preview.plan.sessions),
        "weighted_explanations_present": all(s.priority_explanation for s in preview.plan.sessions),
        "estimated_durations_labelled": all(s.duration_is_estimated for s in preview.plan.sessions),
        "daily_caps_respected": all(sum(s.planned_duration_minutes for s in preview.plan.sessions
            if s.starts_at.date() == day) <= 90 for day in {s.starts_at.date() for s in preview.plan.sessions}),
        "source_ids_are_synthetic": all(ObjectId.is_valid(x) for x in preview.plan.academic_source_ids),
    }
    for key, passed in checks.items():
        print(f"{'PASS' if passed else 'FAIL'} | {key}")
    print(f"Offline study planning smoke: {sum(checks.values())}/{len(checks)} passed")
    return 0 if all(checks.values()) else 1


async def mongo_smoke(database_name, *, debug=False):
    if not re.fullmatch(r"studypilot_(test|dev|sandbox)_[a-z0-9_]{3,40}", database_name):
        print("Refusing Mongo test: database must match studypilot_(test|dev|sandbox)_<unique_suffix>.")
        return 2
    try:
        from app.config import Settings
        config = Settings()
    except Exception:
        print("MongoDB settings are invalid; check the isolated test configuration.")
        return 2
    uri = os.environ.get("MONGODB_URI") or config.mongodb_uri
    if not uri:
        print("MONGODB_URI is not configured.")
        return 2
    if database_name in {config.mongodb_db_name, config.whatsapp_live_database_name} or config.whatsapp_runtime_environment == "live":
        print("Refusing Mongo test: use a database distinct from the configured database and a non-live runtime.")
        return 2
    confirmation = input(f"This writes one synthetic study plan to database {database_name}. Type USE ISOLATED STUDY PLAN TEST DB: ")
    if confirmation != "USE ISOLATED STUDY PLAN TEST DB":
        print("MongoDB smoke was not confirmed.")
        return 2
    from pymongo import AsyncMongoClient
    student_id = ObjectId()
    operation_id = f"studyplan_smoke_{uuid4().hex}"
    client = None
    database = None
    stage = "Database connection"
    succeeded = False
    cleanup_error = None
    database_connected = False
    try:
        client = AsyncMongoClient(uri, connectTimeoutMS=15000, serverSelectionTimeoutMS=15000, tz_aware=True)
        database = client[database_name]
        await client.admin.command("ping")
        database_connected = True
        debug_stage(debug, "Database connection", True)
        stage = "Index initialization"
        repository = StudyPlanRepository(database)
        await repository.ensure_indexes()
        debug_stage(debug, "Index initialization", True)
        stage = "Synthetic record creation"
        fixture = ContextFixture(str(student_id))
        synthetic_context = await fixture.get_context(str(student_id))
        if not synthetic_context.tasks:
            raise RuntimeError("synthetic academic context is empty")
        debug_stage(debug, "Synthetic record creation (in-memory authorized context fixture)", True)
        service = StudyPlanningService(repository, fixture,
                                       clock=lambda: datetime(2035, 1, 1, 7, tzinfo=timezone.utc))
        stage = "Plan generation"
        preview = await service.preview(str(student_id), period="daily", start_date=date(2035, 1, 1),
                                        available_minutes=90, subjects=["Synthetic AI"],
                                        preferences={"study_start": "08:00", "study_end": "20:00"})
        if not preview.plan.sessions:
            raise RuntimeError("synthetic plan preview was empty")
        debug_stage(debug, "Plan generation", True)
        stage = "Plan persistence"
        saved = await service.save_preview(str(student_id), preview, operation_id)
        debug_stage(debug, "Plan persistence", True)
        stage = "Plan retrieval"
        retrieved = await repository.get(str(student_id), "daily", date(2035, 1, 1))
        if not retrieved or retrieved.get("plan_id") != saved.plan_id:
            raise RuntimeError("persisted synthetic plan could not be retrieved")
        debug_stage(debug, "Plan retrieval", True)
        succeeded = True
        print(f"MongoDB isolated smoke: stored and retrieved synthetic plan version {saved.plan_version}.")
    except Exception as exc:
        print("MongoDB smoke failed. Check connectivity, permissions and the isolated test database configuration.")
        debug_stage(debug, stage, False, exc)
    finally:
        if database is not None and database_connected:
            try:
                result = await database["study_plans"].delete_one({"student_id": student_id})
                if debug:
                    message = "one synthetic owner-scoped plan removed" if result.deleted_count else "no synthetic plan had been persisted"
                    print(f"PASS | Synthetic data cleanup ({message})")
            except Exception as exc:
                cleanup_error = exc
                debug_stage(debug, "Synthetic data cleanup", False, exc)
                print("Synthetic cleanup failed; remove only the generated synthetic study_plans record manually.")
        elif debug:
            print("PASS | Synthetic data cleanup (no database write was possible)")
        if client is not None:
            await client.close()
    return 0 if succeeded and cleanup_error is None else 1


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--mongo-test-db", help="explicit isolated database, e.g. studypilot_test_local_001")
    parser.add_argument("--debug", action="store_true", help="show sanitized stage diagnostics for the MongoDB smoke")
    args = parser.parse_args()
    if args.debug and not args.mongo_test_db:
        parser.error("--debug is available with --mongo-test-db")
    return asyncio.run(mongo_smoke(args.mongo_test_db, debug=args.debug) if args.mongo_test_db else offline_smoke())


if __name__ == "__main__":
    raise SystemExit(main())
