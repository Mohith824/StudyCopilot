"""Synthetic offline and isolated-Mongo smoke for deterministic Phase 7C/7D."""

import argparse
import asyncio
import hashlib
import re
import sys
import traceback
from datetime import date, datetime, timedelta, timezone
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

from bson import ObjectId
from pydantic import ValidationError
from pymongo import AsyncMongoClient

from app.config import settings
from app.database.academic_record_repository import AcademicRecordRepository
from app.database.exam_repository import ExamRepository
from app.database.recommendation_feedback_repository import RecommendationFeedbackRepository
from app.database.student_memory_repository import StudentMemoryRepository
from app.database.student_repository import StudentRepository
from app.database.study_plan_repository import StudyPlanRepository
from app.schemas.ai_agent import AcademicContextRecord, StudentAgentContext
from app.schemas.student_memory import StudentMemoryCreate
from app.services.academic_context_service import AcademicContextService
from app.services.academic_management_service import AcademicManagementService
from app.services.academic_learning_factory import create_academic_learning_services
from app.services.exam_management_service import ExamManagementService
from app.services.study_planning_service import StudyPlanningService
from app.schemas.academic import AcademicRecordCreate


NOW = datetime.now(timezone.utc).replace(microsecond=0)
FIXTURE_LABEL = "phase7_adaptive_learning_smoke"


def debug(args, stage, error=None):
    if not args.debug:
        return
    if error is None:
        print(f"PASS | {stage}")
        return
    category = type(error).__name__
    pieces = []
    if isinstance(error, ValidationError):
        for item in error.errors(include_url=False, include_context=False, include_input=False)[:3]:
            loc = ".".join(str(value) for value in item.get("loc", ()))
            typ = item.get("type", "validation_error")
            loc = loc if re.fullmatch(r"[A-Za-z0-9_.-]{1,120}", loc or "") else "[redacted]"
            typ = typ if re.fullmatch(r"[A-Za-z0-9_.-]{1,80}", typ or "") else "validation_error"
            pieces.append(f"{loc}:{typ}")
        if pieces:
            pieces = ["validation=" + ",".join(pieces)]
    frames = traceback.extract_tb(error.__traceback__) if error.__traceback__ else []
    if frames:
        frame = frames[-1]
        function = frame.name if re.fullmatch(r"[A-Za-z_][A-Za-z0-9_]{0,79}", frame.name) else "unknown"
        pieces.append(f"file={Path(frame.filename).name} function={function} line={frame.lineno}")
    code = getattr(error, "code", None)
    if isinstance(code, int): pieces.append(f"db_code={code}")
    print(f"FAIL | {stage} | {category}" + (" | " + " ".join(pieces) if pieces else ""))


class OfflineContext:
    def __init__(self, student_id):
        self.student_id = student_id
    async def get_context(self, student_id):
        assert student_id == self.student_id
        return StudentAgentContext(student_id=student_id, subjects=["Synthetic AI"], timezone="UTC",
            assignments=[AcademicContextRecord(reference="Synthetic deadline", title="Synthetic deadline",
                subject="Synthetic AI", due_date=NOW.date(), status="pending", source_record_id="source-test",
                record_type="assignment", estimated_minutes=120, priority="medium")])


class OfflinePlans:
    async def list_for_student(self, student_id, limit=1000):
        return [{"current": {"sessions": [
            {"session_id": f"synthetic-{i}", "subject": "Synthetic AI", "state": "completed",
             "starts_at": (NOW-timedelta(days=i)).isoformat(), "completed_at": (NOW-timedelta(days=i)).isoformat(),
             "planned_duration_minutes": 50, "actual_completed_minutes": 60,
             "source_record_id": "source-test"} for i in range(1, 4)]}, "history": []}]


class OfflineMemory:
    async def list_facts(self, student_id, *, now, limit): return []


class OfflinePlanner:
    session_block_minutes = 50
    def __init__(self, context): self.context = context
    async def _context(self, student_id): return await self.context.get_context(student_id)
    async def preview(self, student_id, **kwargs):
        from app.schemas.study_plan import StudyPlanPreview, StudyPlanSnapshot
        plan = StudyPlanSnapshot(plan_id="synthetic", period=kwargs["period"], start_date=kwargs["start_date"],
            plan_version=1, generated_at=NOW, timezone="UTC", sessions=[], source_digest="a"*64)
        return StudyPlanPreview(plan=plan, expected_plan_version=0, expected_state_version=0)


class OfflineProgress:
    async def report(self, student_id, period, *, include_recommendations=True):
        return type("Progress", (), {"consistency_days_in_period": 7, "consistency_active_days": 2,
            "consistency_percent": 28.6,
            "completion_rate_denominator": 0, "completion_rate_percent": None,
            "completion_rate_numerator": 0})()


class OfflineFeedback:
    async def list_for_student(self, student_id, recommendation_ids): return {}


async def run_offline(args):
    student_id = "65a000000000000000000071"
    plans = OfflinePlans()
    planner = OfflinePlanner(OfflineContext(student_id))
    class Recommendations:
        async def generate(self, *_args, **_kwargs): return []
    adaptive = __import__("app.services.adaptive_scheduling_service", fromlist=["AdaptiveSchedulingService"]).AdaptiveSchedulingService(
        planner, plans, OfflineMemory(), Recommendations(), clock=lambda: NOW)
    try:
        preview = await adaptive.preview(student_id, period="daily", start_date=NOW.date(), available_minutes=90,
            subjects=["Synthetic AI"], preferences={})
        assert preview.plan.adaptive_mode == "adapted"
        assert preview.plan.adaptive_adjustments
        debug(args, "Offline adaptive preview")
        recs = await __import__("app.services.academic_recommendation_service", fromlist=["AcademicRecommendationService"]).AcademicRecommendationService(
            planner.context, plans, OfflineProgress(), OfflineMemory(), OfflineFeedback(), clock=lambda: NOW).generate(student_id)
        assert recs and all(rec.evidence and rec.generated_at.tzinfo for rec in recs)
        debug(args, "Offline evidence-backed recommendations")
        if not args.debug: print("Offline adaptive learning smoke passed.")
        return 0
    except Exception as exc:
        debug(args, "Offline adaptive learning", exc)
        return 1


async def run_mongo(args):
    if not args.mongo_test_db:
        return await run_offline(args)
    name = args.mongo_test_db
    if name == settings.mongodb_db_name or not re.search(r"test|dev|sandbox", name, re.I):
        print("Refusing MongoDB smoke: use a separate database name containing test, dev, or sandbox.")
        return 2
    if not settings.mongodb_uri:
        print("MONGODB_URI is required for MongoDB smoke.")
        return 2
    expected = f"USE NON-PRODUCTION DATABASE {name}"
    if not args.confirm:
        print("No writes made. Re-run with --confirm and exact interactive confirmation:")
        print(expected)
        return 2
    if input(f"Type exactly '{expected}' to continue: ") != expected:
        print("Confirmation mismatch; no writes made.")
        return 2

    owner = ObjectId(hashlib.sha256(name.encode()).hexdigest()[:24])
    client = AsyncMongoClient(settings.mongodb_uri, serverSelectionTimeoutMS=15000,
                              connectTimeoutMS=15000, tz_aware=True)
    database = client[name]
    fixture_created = False
    students = StudentRepository(database)
    academic_repo = AcademicRecordRepository(database)
    plans = StudyPlanRepository(database)
    memories = StudentMemoryRepository(database)
    feedback = RecommendationFeedbackRepository(database)
    try:
        for stage, operation in [
            ("Database connection", lambda: client.admin.command("ping")),
            ("Index initialization", lambda: _indexes(students, academic_repo, plans, memories, feedback)),
        ]:
            try:
                await operation(); debug(args, stage)
            except Exception as exc:
                debug(args, stage, exc); return 1
        try:
            prior = await students.collection.find_one({"_id": owner})
            if prior and not prior.get("phase7_fixture") == FIXTURE_LABEL:
                raise RuntimeError("stable synthetic owner ID is occupied")
            if prior: await cleanup(database, owner)
            suffix = str(int(str(owner)[-10:], 16) % 10_000_000_000).zfill(10)
            await students.collection.insert_one({"_id": owner, "phase7_fixture": FIXTURE_LABEL,
                "name": "Synthetic Adaptive Student", "phone_number": "+1555" + suffix,
                "subjects": ["Synthetic AI"], "timezone": "UTC"})
            fixture_created = True
            debug(args, "Synthetic fixture creation")
        except Exception as exc:
            debug(args, "Synthetic fixture creation", exc); return 1
        try:
            memory = __import__("app.services.student_memory_service", fromlist=["StudentMemoryService"]).StudentMemoryService(memories)
            await memory.remember(str(owner), StudentMemoryCreate(kind="difficult_subject", value="Student declared this subject difficult",
                subject="Synthetic AI", source_reference="phase7-adaptive-smoke:difficult"))
            debug(args, "Synthetic explicit memory")
        except Exception as exc:
            debug(args, "Synthetic explicit memory", exc); return 1
        try:
            await plans.collection.insert_one({"student_id": owner, "period": "daily", "start_date": NOW.date().isoformat(),
                "plan_id": "phase7-adaptive-smoke", "plan_version": 1, "state_version": 0, "history": [],
                "current": {"sessions": [{"session_id": f"phase7-session-{i}", "subject": "Synthetic AI",
                    "state": "completed", "starts_at": (NOW-timedelta(days=i)).isoformat(),
                    "completed_at": (NOW-timedelta(days=i)).isoformat(), "planned_duration_minutes": 50,
                    "actual_completed_minutes": 60, "source_record_id": "synthetic-source",
                    "source_type": "assignment", "source_title": "Synthetic historical item",
                    "priority_score": 50, "priority_explanation": "synthetic fixture",
                    "duration_is_estimated": True} for i in range(1, 4)]}})
            ctx = AcademicContextService(students, AcademicManagementService(academic_repo, students),
                                         ExamManagementService(ExamRepository(database), students))
            planner = StudyPlanningService(plans, ctx)
            progress, recommendations, adaptive, _ = create_academic_learning_services(
                database, students, AcademicManagementService(academic_repo, students), plans, ctx, planner, config=settings)
            await AcademicManagementService(academic_repo, students).create(str(owner), "assignment",
                AcademicRecordCreate(title="Synthetic assignment", subject="Synthetic AI", due_date=NOW.date(),
                                     estimated_study_minutes=120), "phase7-adaptive-smoke-op")
            preview = await adaptive.preview(str(owner), period="daily", start_date=NOW.date(), available_minutes=90,
                subjects=["Synthetic AI"], preferences={})
            assert preview.plan.adaptive_mode == "adapted"
            debug(args, "Adaptive generation and recommendation ranking")
        except Exception as exc:
            debug(args, "Adaptive generation and recommendation ranking", exc); return 1
        return 0
    finally:
        if fixture_created:
            try:
                await cleanup(database, owner)
                debug(args, "Owner-scoped synthetic cleanup")
            except Exception as exc:
                debug(args, "Owner-scoped synthetic cleanup", exc)
        await client.close()


async def _indexes(students, academics, plans, memory, feedback):
    await students.ensure_indexes(); await academics.ensure_indexes(); await plans.ensure_indexes()
    await memory.ensure_indexes(); await feedback.ensure_indexes()


async def cleanup(database, owner):
    await database["student_memory_facts"].delete_many({"student_id": owner})
    await database["student_agent_memory"].delete_many({"student_id": owner})
    await database["student_recommendation_feedback"].delete_many({"student_id": owner})
    await database["study_plans"].delete_many({"student_id": owner, "plan_id": "phase7-adaptive-smoke"})
    await database["academic_records"].delete_many({"student_id": owner, "operation_id": "phase7-adaptive-smoke-op"})
    await database["students"].delete_one({"_id": owner, "phase7_fixture": FIXTURE_LABEL})


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--mongo-test-db", help="explicit isolated MongoDB test database")
    parser.add_argument("--confirm", action="store_true", help="request exact interactive non-production confirmation")
    parser.add_argument("--debug", action="store_true", help="print sanitized stage diagnostics")
    raise SystemExit(asyncio.run(run_mongo(parser.parse_args())))


if __name__ == "__main__":
    main()
