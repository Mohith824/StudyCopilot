"""Offline synthetic academic smoke, with an opt-in isolated MongoDB mode."""

import argparse
import asyncio
from datetime import date, datetime, time, timezone
from pathlib import Path
import re
import sys
from uuid import uuid4

PROJECT_ROOT = Path(__file__).resolve().parents[1]
if str(PROJECT_ROOT) not in sys.path:
    sys.path.insert(0, str(PROJECT_ROOT))

from bson import ObjectId

from app.ai.academic_tools import create_academic_tool_registry
from app.ai.tool_registry import ToolDispatcher
from app.config import Settings
from app.database.academic_record_repository import AcademicRecordRepository
from app.database.exam_repository import ExamRepository
from app.database.student_repository import StudentRepository
from app.schemas.academic import AcademicRecordCreate, ExamCreate
from app.schemas.ai_agent import AgentIdentityContext, StudentAgentContext
from app.schemas.ai_intent import AcademicEntities, AcademicIntent, AcademicIntentResult
from app.services.academic_context_service import AcademicContextService
from app.services.academic_management_service import AcademicManagementService
from app.services.ai_agent_orchestrator import AgentOrchestrator
from app.services.exam_management_service import ExamManagementService
from app.services.student_service import StudentService


class SmokeClassifier:
    async def classify(self, text, **kwargs):
        clean = text.casefold()
        if "assignment" in clean:
            return AcademicIntentResult(
                intent=AcademicIntent.ADD_ASSIGNMENT,
                entities=AcademicEntities(
                    assignment_title="Synthetic AI assignment", subject="Artificial Intelligence",
                    deadline_date=date.today(),
                ),
            )
        if "exam" in clean:
            return AcademicIntentResult(
                intent=AcademicIntent.ADD_EXAM,
                entities=AcademicEntities(
                    exam_name="Synthetic CV exam", subject="Computer Vision", exam_date=date.today(),
                ),
            )
        return AcademicIntentResult(
            intent=AcademicIntent.CREATE_TASK,
            entities=AcademicEntities(task_title="Synthetic study task"),
        )


class OfflineContext:
    async def get_context(self, student_id):
        return StudentAgentContext(
            student_id=student_id,
            subjects=["Artificial Intelligence", "Computer Vision"],
            department="Synthetic Studies", semester=2, timezone="UTC",
        )


class OfflineRecordRepository:
    def __init__(self):
        self.rows = []

    async def create(self, document):
        if any(row.get("student_id") == document["student_id"] and row.get("operation_id") == document["operation_id"] for row in self.rows):
            from pymongo.errors import DuplicateKeyError

            raise DuplicateKeyError("duplicate synthetic operation")
        document["_id"] = ObjectId()
        self.rows.append(dict(document))

    async def get_by_operation(self, student_id, operation_id):
        return next((row for row in self.rows if row.get("student_id") == student_id and row.get("operation_id") == operation_id), None)

    async def list_records(self, query, *, limit=100):
        return [row for row in self.rows if all(row.get(key) == value for key, value in query.items() if not isinstance(value, dict))][:limit]

    async def find_reference(self, query, reference):
        return [row for row in self.rows if all(row.get(key) == value for key, value in query.items() if not isinstance(value, dict)) and row["title"].casefold() == reference.casefold()]


class OfflineExamRepository:
    def __init__(self):
        self.rows = []

    async def create(self, document):
        if any(row.get("student_id") == document["student_id"] and row.get("operation_id") == document["operation_id"] for row in self.rows):
            from pymongo.errors import DuplicateKeyError

            raise DuplicateKeyError("duplicate synthetic operation")
        document["_id"] = ObjectId()
        self.rows.append(dict(document))

    async def get_by_operation(self, student_id, operation_id):
        return next((row for row in self.rows if row.get("student_id") == student_id and row.get("operation_id") == operation_id), None)

    async def list_exams(self, query, *, limit=100):
        return [row for row in self.rows if all(row.get(key) == value for key, value in query.items() if not isinstance(value, dict))][:limit]

    async def find_reference(self, query, reference):
        return [row for row in self.rows if all(row.get(key) == value for key, value in query.items() if not isinstance(value, dict)) and reference.casefold() in {row["title"].casefold(), row["subject"].casefold()}]


class OfflineStudentRepository:
    def __init__(self, student_id):
        self.item = {
            "_id": ObjectId(student_id), "name": "Synthetic student", "department": "Synthetic Studies",
            "semester": 2, "subjects": ["Artificial Intelligence", "Computer Vision"],
            "timezone": "UTC", "preferences": {"study_start": time(8), "study_end": time(20), "language": "en"},
        }

    async def get_student_by_id(self, student_id):
        return self.item if student_id == self.item["_id"] else None


async def offline_smoke() -> int:
    student_id = str(ObjectId())
    students = OfflineStudentRepository(student_id)
    academic_repo, exam_repo = OfflineRecordRepository(), OfflineExamRepository()
    academic = AcademicManagementService(academic_repo, students)
    exams = ExamManagementService(exam_repo, students)
    context = AcademicContextService(students, academic, exams)
    agent = AgentOrchestrator(
        SmokeClassifier(), ToolDispatcher(create_academic_tool_registry(academic, exams)), context_provider=context,
    )
    identity = AgentIdentityContext(scope_key="offline-synthetic", verified=True, student_id=student_id)
    task = await agent.handle("Add a study task", identity=identity, synthetic_input=True)
    task_done = await agent.handle("CONFIRM", identity=identity, synthetic_input=True)
    task_persisted = task_done.tool_status == "success" and len(academic_repo.rows) == 1
    assignment = await agent.handle("Add an AI assignment", identity=identity, synthetic_input=True)
    assignment_done = await agent.handle("CONFIRM", identity=identity, synthetic_input=True)
    assignment_persisted_once = assignment_done.tool_status == "success" and len(academic_repo.rows) == 2
    exam = await agent.handle("Record my CV exam", identity=identity, synthetic_input=True)
    exam_done = await agent.handle("CONFIRM", identity=identity, synthetic_input=True)
    checks = {
        "task_requires_confirmation": task.status == "confirmation_required",
        "task_persisted": task_persisted,
        "assignment_requires_confirmation": assignment.status == "confirmation_required",
        "assignment_persisted_once": assignment_persisted_once,
        "exam_requires_confirmation": exam.status == "confirmation_required",
        "date_only_exam_persisted": exam_done.tool_status == "success" and exam_done.result_data["item"]["exam_time"] is None,
    }
    for name, passed in checks.items():
        print(f"{'PASS' if passed else 'FAIL'} | {name}")
    print(f"Offline academic smoke: {sum(checks.values())}/{len(checks)} passed")
    return 0 if all(checks.values()) else 1


async def mongo_smoke(database_name: str) -> int:
    config = Settings()
    if not config.mongodb_uri:
        print("MongoDB mode requires MONGODB_URI in the process environment or configured local settings.")
        return 2
    dedicated_name = re.search(r"(?:^|[_-])(?:test|dev|sandbox)(?:[_-]|$)", database_name, re.I)
    invalid_name = (
        not database_name or len(database_name) > 64
        or any(character in database_name for character in '/\\."$*<>:|?')
    )
    if invalid_name or database_name == config.mongodb_db_name or dedicated_name is None:
        print("Select a separate database name containing test, dev, or sandbox; production names are rejected.")
        return 2
    confirmation = input(f"This creates and cleans one synthetic student in {database_name}. Type USE NON-PRODUCTION DATABASE {database_name}: ")
    if confirmation != f"USE NON-PRODUCTION DATABASE {database_name}":
        print("MongoDB test was not confirmed.")
        return 2

    from pymongo import AsyncMongoClient
    from pymongo.errors import PyMongoError

    client = None
    inserted_student_id = None
    try:
        client = AsyncMongoClient(
            config.mongodb_uri,
            serverSelectionTimeoutMS=15_000,
            connectTimeoutMS=15_000,
            tz_aware=True,
        )
        database = client[database_name]
        await client.admin.command("ping")
        students = StudentRepository(database)
        academic_repo = AcademicRecordRepository(database)
        exam_repo = ExamRepository(database)
        await students.ensure_indexes()
        await academic_repo.ensure_indexes()
        await exam_repo.ensure_indexes()
        digits = uuid4().int % 100_000_000_000
        created = await StudentService(students).create({
            "name": "Synthetic Academic Smoke Student",
            "phone_number": f"+1555{digits:011d}",
            "department": "Synthetic Studies",
            "semester": 2,
            "subjects": ["Artificial Intelligence", "Computer Vision"],
            "timezone": "UTC",
            "preferences": {"study_start": "08:00", "study_end": "20:00", "language": "en"},
        })
        inserted_student_id = ObjectId(created["id"])
        academic = AcademicManagementService(academic_repo, students)
        exams = ExamManagementService(exam_repo, students)
        operation_id = uuid4().hex
        task = await academic.create(
            created["id"], "task", AcademicRecordCreate(title="Synthetic Mongo task"), operation_id,
        )
        repeated = await academic.create(
            created["id"], "task", AcademicRecordCreate(title="Synthetic Mongo task"), operation_id,
        )
        exam = await exams.add(
            created["id"], ExamCreate(
                subject="Computer Vision", title="Synthetic Mongo exam", exam_date=datetime.now(timezone.utc).date(),
            ), uuid4().hex,
        )
        checks = task.title == "Synthetic Mongo task" and repeated.title == task.title and exam.exam_time is None
        print(f"{'PASS' if checks else 'FAIL'} | isolated MongoDB academic smoke")
        return 0 if checks else 1
    except (PyMongoError, OSError, TimeoutError):
        print("MongoDB smoke could not connect or complete. Check DNS, network, and database access.")
        return 2
    finally:
        if client is not None:
            if inserted_student_id is not None:
                try:
                    await database["academic_records"].delete_many({"student_id": inserted_student_id})
                    await database["exams"].delete_many({"student_id": inserted_student_id})
                    await database["students"].delete_one({"_id": inserted_student_id})
                except (PyMongoError, OSError, TimeoutError):
                    print("Synthetic database cleanup could not be confirmed; inspect the selected test database.")
            try:
                await client.close()
            except (PyMongoError, OSError, TimeoutError):
                print("MongoDB client shutdown did not complete cleanly.")


async def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument(
        "--mongo-test-db", metavar="DATABASE",
        help="explicit non-production MongoDB database name; requires exact interactive confirmation",
    )
    args = parser.parse_args()
    return await mongo_smoke(args.mongo_test_db) if args.mongo_test_db else await offline_smoke()


if __name__ == "__main__":
    raise SystemExit(asyncio.run(main()))
