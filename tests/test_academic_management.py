"""Synthetic service and agent integration tests for Phase 5A/5B."""

import asyncio
from datetime import date, datetime, time, timedelta, timezone

from bson import ObjectId
import pytest

from app.ai.academic_tools import create_academic_tool_registry
from app.ai.tool_registry import ToolDispatcher
from app.database.academic_record_repository import AcademicRecordRepository
from app.database.exam_repository import ExamRepository
from app.schemas.academic import AcademicRecordCreate, AcademicRecordUpdate, ExamCreate, ExamUpdate
from app.schemas.ai_agent import AgentIdentityContext
from app.schemas.ai_intent import AcademicEntities, AcademicIntent, AcademicIntentResult
from app.services.academic_context_service import AcademicContextService
from app.services.academic_management_service import (
    AcademicManagementService,
    AcademicOperationConflict,
    AcademicRecordNotFound,
    AcademicValidationError,
    AmbiguousAcademicReference,
)
from app.services.ai_agent_orchestrator import AgentOrchestrator
from app.services.exam_management_service import ExamManagementService


class FakeStudentRepository:
    def __init__(self, *students):
        self.students = {student["_id"]: student for student in students}

    async def get_student_by_id(self, student_id):
        return self.students.get(student_id)


def student(student_id=None, *, subjects=None, timezone_name="Asia/Kolkata"):
    return {
        "_id": student_id or ObjectId(),
        "name": "Synthetic Learner",
        "department": "Synthetic Studies",
        "semester": 2,
        "subjects": subjects or ["Artificial Intelligence", "Computer Vision"],
        "timezone": timezone_name,
        "preferences": {"study_start": time(8), "study_end": time(20), "language": "en"},
    }


def matches(document, query):
    for key, expected in query.items():
        actual = document.get(key)
        if isinstance(expected, dict):
            for operator, value in expected.items():
                if operator == "$ne" and actual == value:
                    return False
                if operator == "$in" and actual not in value:
                    return False
                if operator == "$gte" and (actual is None or actual < value):
                    return False
                if operator == "$lte" and (actual is None or actual > value):
                    return False
                if operator == "$lt" and (actual is None or actual >= value):
                    return False
        elif isinstance(actual, list) and expected in actual:
            continue
        elif actual != expected:
            return False
    return True


class MemoryCollection:
    def __init__(self, owner):
        self.owner = owner

    async def find_one(self, query, projection=None):
        row = next((item for item in self.owner.rows if matches(item, query)), None)
        if row is None or projection is None:
            return row
        return {key: value for key, value in row.items() if key in projection}


class MemoryAcademicRecordRepository:
    def __init__(self):
        self.rows = []
        self.collection = MemoryCollection(self)
        self.lock = asyncio.Lock()
        self.fail_create = False

    async def create(self, document):
        if self.fail_create:
            raise RuntimeError("synthetic storage failure")
        async with self.lock:
            if document.get("operation_id") and any(
                row.get("student_id") == document["student_id"]
                and row.get("operation_id") == document["operation_id"]
                for row in self.rows
            ):
                from pymongo.errors import DuplicateKeyError

                raise DuplicateKeyError("synthetic unique index")
            document["_id"] = ObjectId()
            self.rows.append(dict(document))
        return document

    async def get_by_operation(self, student_id, operation_id):
        return next((row for row in self.rows if row.get("student_id") == student_id and row.get("operation_id") == operation_id), None)

    async def list_records(self, query, *, limit=100):
        return [row for row in self.rows if matches(row, query)][:limit]

    async def find_reference(self, query, reference):
        return [row for row in self.rows if matches(row, query) and row["title"].casefold() == reference.strip().casefold()][:2]

    async def update(self, query, changes, operation_id):
        row = next((item for item in self.rows if matches(item, query)), None)
        if row is None:
            return None
        if operation_id in row.get("applied_operation_ids", []):
            return row
        row.update(changes, updated_at=datetime.now(timezone.utc))
        row.setdefault("applied_operation_ids", []).append(operation_id)
        return row

    async def complete(self, query, operation_id):
        row = next((item for item in self.rows if matches(item, query) and item["status"] != "completed"), None)
        if row is not None:
            now = datetime.now(timezone.utc)
            row.update(status="completed", completed_at=now, updated_at=now)
            row.setdefault("applied_operation_ids", []).append(operation_id)
            return row
        row = next((item for item in self.rows if matches(item, query) and item["status"] == "completed"), None)
        return row

    async def soft_delete(self, query, operation_id):
        row = next((item for item in self.rows if matches(item, query) and not item.get("is_deleted")), None)
        if row is not None:
            now = datetime.now(timezone.utc)
            row.update(is_deleted=True, deleted_at=now, updated_at=now)
            row.setdefault("applied_operation_ids", []).append(operation_id)
            return row
        return next((item for item in self.rows if matches(item, query) and operation_id in item.get("applied_operation_ids", [])), None)


class MemoryExamRepository:
    def __init__(self):
        self.rows = []
        self.lock = asyncio.Lock()
        self.fail_create = False

    async def create(self, document):
        if self.fail_create:
            raise RuntimeError("synthetic storage failure")
        async with self.lock:
            if any(row.get("student_id") == document["student_id"] and row.get("operation_id") == document["operation_id"] for row in self.rows):
                from pymongo.errors import DuplicateKeyError

                raise DuplicateKeyError("synthetic unique index")
            document["_id"] = ObjectId()
            self.rows.append(dict(document))
        return document

    async def get_by_operation(self, student_id, operation_id):
        return next((row for row in self.rows if row.get("student_id") == student_id and row.get("operation_id") == operation_id), None)

    async def list_exams(self, query, *, limit=100):
        return [row for row in self.rows if matches(row, query)][:limit]

    async def find_reference(self, query, reference):
        clean = reference.strip().casefold()
        return [row for row in self.rows if matches(row, query_without_or(query)) and clean in {row["title"].casefold(), row["subject"].casefold()}][:2]

    async def update(self, query, changes, operation_id):
        row = next((item for item in self.rows if matches(item, query)), None)
        if row is None:
            return None
        if operation_id in row.get("applied_operation_ids", []):
            return row
        row.update(changes, updated_at=datetime.now(timezone.utc))
        row.setdefault("applied_operation_ids", []).append(operation_id)
        return row

    async def soft_delete(self, query, operation_id):
        row = next((item for item in self.rows if matches(item, query) and not item.get("is_deleted")), None)
        if row is not None:
            now = datetime.now(timezone.utc)
            row.update(is_deleted=True, deleted_at=now, updated_at=now)
            row.setdefault("applied_operation_ids", []).append(operation_id)
            return row
        return next((item for item in self.rows if matches(item, query) and operation_id in item.get("applied_operation_ids", [])), None)


def query_without_or(query):
    return {key: value for key, value in query.items() if key != "$or"}


class SequenceClassifier:
    def __init__(self, *results):
        self.results = list(results)
        self.calls = 0

    async def classify(self, text, **kwargs):
        self.calls += 1
        return self.results.pop(0)


def setup_services(*students):
    student_repository = FakeStudentRepository(*students)
    record_repository = MemoryAcademicRecordRepository()
    exam_repository = MemoryExamRepository()
    academic = AcademicManagementService(record_repository, student_repository)
    exams = ExamManagementService(exam_repository, student_repository)
    context = AcademicContextService(student_repository, academic, exams)
    return student_repository, record_repository, exam_repository, academic, exams, context


class RecordingCollection:
    def __init__(self):
        self.indexes = []
        self.selector = None
        self.update_document = None

    async def create_index(self, keys, **kwargs):
        self.indexes.append((keys, kwargs))

    async def find_one_and_update(self, selector, update, **kwargs):
        self.selector = selector
        self.update_document = update
        return {"_id": ObjectId(), "student_id": selector["student_id"]}

    async def find_one(self, selector, projection=None):
        return {"_id": ObjectId(), "student_id": selector["student_id"]}


class RecordingDatabase:
    def __init__(self):
        self.collections = {}

    def __getitem__(self, name):
        return self.collections.setdefault(name, RecordingCollection())


@pytest.mark.anyio
async def test_mongo_indexes_and_mutation_updates_keep_student_scope_and_operation_keys():
    database = RecordingDatabase()
    records = AcademicRecordRepository(database)
    exams = ExamRepository(database)
    await records.ensure_indexes()
    await exams.ensure_indexes()
    assert {item[1]["name"] for item in database["academic_records"].indexes} >= {
        "ix_academic_owner_type_status", "ix_academic_owner_type_deadline",
        "ix_academic_owner_subject_deadline", "uq_academic_owner_operation",
    }
    assert {item[1]["name"] for item in database["exams"].indexes} >= {
        "ix_exam_owner_date_active", "ix_exam_owner_subject_date", "uq_exam_owner_operation",
    }
    owner = ObjectId()
    await records.update({"student_id": owner, "record_type": "task"}, {"priority": "high"}, "op-id")
    assert database["academic_records"].selector["student_id"] == owner
    assert database["academic_records"].selector["applied_operation_ids"] == {"$ne": "op-id"}
    assert database["academic_records"].update_document["$addToSet"] == {"applied_operation_ids": "op-id"}
    await exams.update({"student_id": owner}, {"preparation_status": "ready"}, "exam-op")
    assert database["exams"].selector["student_id"] == owner
    assert database["exams"].selector["applied_operation_ids"] == {"$ne": "exam-op"}


@pytest.mark.anyio
async def test_mongo_smoke_uses_15_second_timeouts_and_sanitizes_connection_errors(monkeypatch, capsys):
    from types import SimpleNamespace

    from pymongo.errors import ServerSelectionTimeoutError
    import pymongo
    from scripts import test_academic_management as smoke

    calls = {}

    class FakeClient:
        def __init__(self, uri, **kwargs):
            calls["uri"] = uri
            calls["kwargs"] = kwargs
            self.admin = self

        def __getitem__(self, name):
            return object()

        async def command(self, command):
            raise ServerSelectionTimeoutError("sensitive driver details should not print")

        async def close(self):
            calls["closed"] = True

    monkeypatch.setattr(smoke, "Settings", lambda: SimpleNamespace(
        mongodb_uri="mongodb+srv://synthetic", mongodb_db_name="studypilot",
    ))
    monkeypatch.setattr("builtins.input", lambda _: "USE NON-PRODUCTION DATABASE studypilot_phase5_test")
    monkeypatch.setattr(pymongo, "AsyncMongoClient", FakeClient)

    result = await smoke.mongo_smoke("studypilot_phase5_test")
    output = capsys.readouterr().out
    assert result == 2
    assert calls["kwargs"]["connectTimeoutMS"] == 15_000
    assert calls["kwargs"]["serverSelectionTimeoutMS"] == 15_000
    assert "tlsAllowInvalidCertificates" not in calls["kwargs"]
    assert "tlsInsecure" not in calls["kwargs"]
    assert "sensitive driver details" not in output
    assert "Check DNS, network, and database access." in output
    assert calls["closed"] is True


@pytest.mark.anyio
async def test_task_and_assignment_create_list_filter_update_and_complete():
    owner = student()
    _, repo, _, service, _, _ = setup_services(owner)
    task = await service.create(
        str(owner["_id"]), "task",
        AcademicRecordCreate(title="Read AI chapter", due_date=date(2026, 12, 30)),
        "task-op-1",
    )
    assignment = await service.create(
        str(owner["_id"]), "assignment",
        AcademicRecordCreate(title="AI project", subject="artificial intelligence", due_date=date(2026, 12, 31)),
        "assignment-op-1",
    )
    assert task.due_time is None
    assert assignment.subject == "Artificial Intelligence"
    assert await service.create(
        str(owner["_id"]), "assignment",
        AcademicRecordCreate(title="AI project", subject="Artificial Intelligence", due_date=date(2026, 12, 31)),
        "assignment-op-1",
    ) == assignment
    assert len(repo.rows) == 2

    results = await service.list(str(owner["_id"]), "assignment", subject="Artificial Intelligence", status="open")
    assert [row.title for row in results] == ["AI project"]
    updated = await service.update(
        str(owner["_id"]), "task", "Read AI chapter",
        AcademicRecordUpdate(priority="high", status="in_progress"), "task-update-1",
    )
    assert updated.priority == "high" and updated.status == "in_progress"
    completed = await service.complete(str(owner["_id"]), "Read AI chapter", "task-complete-1")
    assert completed.status == "completed" and completed.completed_at.tzinfo is not None
    assert await service.complete(str(owner["_id"]), "Read AI chapter", "task-complete-1") == completed


@pytest.mark.anyio
async def test_task_validation_deadline_subject_and_status_transition():
    owner = student()
    _, _, _, service, _, _ = setup_services(owner)
    with pytest.raises(AcademicValidationError):
        await service.create(
            str(owner["_id"]), "task",
            AcademicRecordCreate(title="Time without day", due_time=time(9)), "op-time",
        )
    with pytest.raises(AcademicValidationError):
        await service.create(
            str(owner["_id"]), "assignment",
            AcademicRecordCreate(title="Unknown subject", subject="Quantum History"), "op-subject",
        )
    await service.create(str(owner["_id"]), "task", AcademicRecordCreate(title="Done"), "op-done")
    await service.complete(str(owner["_id"]), "Done", "op-complete")
    with pytest.raises(AcademicRecordNotFound):
        await service.update(str(owner["_id"]), "task", "Done", AcademicRecordUpdate(priority="high"), "op-late-update")


@pytest.mark.anyio
async def test_task_deadline_filters_separate_overdue_upcoming_and_completed_records():
    owner = student()
    _, _, _, service, _, _ = setup_services(owner)
    today = datetime.now(timezone.utc).date()
    await service.create(
        str(owner["_id"]), "task", AcademicRecordCreate(title="Overdue open", due_date=today - timedelta(days=1)), "overdue-open"
    )
    await service.create(
        str(owner["_id"]), "task", AcademicRecordCreate(title="Upcoming open", due_date=today + timedelta(days=1)), "upcoming-open"
    )
    await service.create(
        str(owner["_id"]), "task", AcademicRecordCreate(title="Overdue completed", due_date=today - timedelta(days=2)), "overdue-done"
    )
    await service.complete(str(owner["_id"]), "Overdue completed", "complete-overdue")
    overdue = await service.list(str(owner["_id"]), "task", time_filter="overdue")
    upcoming = await service.list(str(owner["_id"]), "task", time_filter="upcoming")
    completed = await service.list(str(owner["_id"]), "task", status="completed")
    assert [item.title for item in overdue] == ["Overdue open"]
    assert [item.title for item in upcoming] == ["Upcoming open"]
    assert [item.title for item in completed] == ["Overdue completed"]


@pytest.mark.anyio
async def test_create_idempotency_is_concurrent_and_rejects_key_reuse_with_changed_data():
    owner = student()
    _, repo, _, service, _, _ = setup_services(owner)
    data = AcademicRecordCreate(title="One durable item")
    results = await asyncio.gather(*[
        service.create(str(owner["_id"]), "task", data, "same-operation") for _ in range(5)
    ])
    assert len(repo.rows) == 1
    assert len({row.id for row in results}) == 1
    with pytest.raises(AcademicOperationConflict):
        await service.create(
            str(owner["_id"]), "task", AcademicRecordCreate(title="Changed payload"), "same-operation"
        )


@pytest.mark.anyio
async def test_replayed_update_operation_does_not_overwrite_a_later_change():
    owner = student()
    _, _, _, service, _, _ = setup_services(owner)
    await service.create(str(owner["_id"]), "task", AcademicRecordCreate(title="Revisable task"), "initial")
    await service.update(str(owner["_id"]), "task", "Revisable task", AcademicRecordUpdate(priority="high"), "update-a")
    later = await service.update(
        str(owner["_id"]), "task", "Revisable task", AcademicRecordUpdate(due_date=date(2027, 1, 3)), "update-b"
    )
    replay = await service.update(
        str(owner["_id"]), "task", "Revisable task", AcademicRecordUpdate(priority="high"), "update-a"
    )
    assert replay.due_date == later.due_date


@pytest.mark.anyio
async def test_delete_is_soft_idempotent_and_never_crosses_student_scope():
    owner, stranger = student(), student()
    _, repo, _, service, _, _ = setup_services(owner, stranger)
    await service.create(str(owner["_id"]), "task", AcademicRecordCreate(title="Private task"), "create-private")
    with pytest.raises(AcademicRecordNotFound):
        await service.complete(str(stranger["_id"]), "Private task", "stranger-op")
    assert await service.delete(str(owner["_id"]), "task", "Private task", "delete-op") is True
    assert await service.delete(str(owner["_id"]), "task", "Private task", "delete-op") is True
    assert repo.rows[0]["is_deleted"] is True
    assert await service.list(str(owner["_id"]), "task") == []


@pytest.mark.anyio
async def test_exam_date_only_timezone_days_remaining_filter_update_and_delete():
    owner = student(timezone_name="Asia/Kolkata")
    _, _, repo, _, service, _ = setup_services(owner)
    from zoneinfo import ZoneInfo

    today = datetime.now(ZoneInfo("Asia/Kolkata")).date()
    exam_date = today.isoformat()
    exam = await service.add(
        str(owner["_id"]),
        ExamCreate(subject="Computer Vision", title="Vision final", exam_date=exam_date),
        "exam-add-1",
    )
    assert exam.exam_time is None
    assert exam.days_remaining == 0
    repeated = await service.add(
        str(owner["_id"]),
        ExamCreate(subject="Computer Vision", title="Vision final", exam_date=exam_date),
        "exam-add-1",
    )
    assert repeated.id == exam.id and len(repo.rows) == 1
    assert len(await service.list(str(owner["_id"]), period="upcoming")) == 1
    updated = await service.update(
        str(owner["_id"]), "Vision final", ExamUpdate(exam_time=time(14, 30)), "exam-update-1"
    )
    assert updated.exam_time == time(14, 30)
    assert await service.delete(str(owner["_id"]), "Vision final", "exam-delete-1") is True
    assert await service.delete(str(owner["_id"]), "Vision final", "exam-delete-1") is True
    assert await service.list(str(owner["_id"]), period="all") == []


@pytest.mark.anyio
async def test_exam_clock_time_is_stored_as_student_local_wall_time_and_returned_with_timezone():
    owner = student(timezone_name="Asia/Kolkata")
    _, _, repo, _, service, _ = setup_services(owner)
    exam = await service.add(
        str(owner["_id"]),
        ExamCreate(subject="Computer Vision", title="Vision exam", exam_date=date(2027, 1, 6),
                   exam_time=time(10, 0, tzinfo=timezone.utc)),
        "exam-local-time",
    )
    assert exam.exam_time == time(10, 0) and exam.exam_time.tzinfo is None
    assert exam.timezone == "Asia/Kolkata"
    assert repo.rows[0]["exam_time"] == "10:00:00"
    assert await service.update(str(owner["_id"]), "Vision exam",
                                ExamUpdate(exam_time=time(11, 30, tzinfo=timezone.utc)), "exam-local-update")
    assert repo.rows[0]["exam_time"] == "11:30:00"


@pytest.mark.anyio
async def test_exam_upcoming_past_subject_and_date_range_filters():
    owner = student()
    _, _, _, _, service, _ = setup_services(owner)
    today = datetime.now(timezone.utc).date()
    await service.add(str(owner["_id"]), ExamCreate(subject="Computer Vision", title="Past exam", exam_date=today - timedelta(days=1)), "past")
    await service.add(str(owner["_id"]), ExamCreate(subject="Artificial Intelligence", title="Upcoming exam", exam_date=today + timedelta(days=1)), "upcoming")
    assert [item.title for item in await service.list(str(owner["_id"]), period="past")] == ["Past exam"]
    assert [item.title for item in await service.list(str(owner["_id"]), period="upcoming", subject="Artificial Intelligence")] == ["Upcoming exam"]


@pytest.mark.anyio
async def test_exam_ambiguity_and_student_subject_validation():
    owner, stranger = student(), student()
    _, _, _, _, service, _ = setup_services(owner, stranger)
    exam_day = datetime.now(timezone.utc).date() + timedelta(days=2)
    for index in range(2):
        await service.add(
            str(owner["_id"]),
            ExamCreate(subject="Computer Vision", title=f"Vision exam {index}", exam_date=exam_day),
            f"exam-{index}",
        )
    with pytest.raises(AmbiguousAcademicReference):
        await service.update(str(owner["_id"]), "Computer Vision", ExamUpdate(preparation_status="ready"), "ambiguous-op")
    assert await service.list(str(stranger["_id"]), period="all", subject="Computer Vision") == []
    with pytest.raises(AcademicValidationError):
        await service.add(
            str(owner["_id"]), ExamCreate(subject="Biology", title="Bio exam", exam_date=exam_day), "bad-subject"
        )


@pytest.mark.anyio
async def test_agent_to_academic_tools_requires_verified_identity_and_confirmations():
    owner = student()
    _, _, _, academic, exams, context_service = setup_services(owner)
    future = datetime.now(timezone.utc).date() + timedelta(days=4)
    classifier = SequenceClassifier(
        AcademicIntentResult(
            intent=AcademicIntent.ADD_ASSIGNMENT,
            entities=AcademicEntities(assignment_title="AI project", subject="Artificial Intelligence", deadline_date=future),
        ),
        AcademicIntentResult(
            intent=AcademicIntent.ADD_EXAM,
            entities=AcademicEntities(exam_name="Vision final", subject="Computer Vision", exam_date=future),
        ),
        AcademicIntentResult(intent=AcademicIntent.VIEW_EXAMS),
    )
    agent = AgentOrchestrator(
        classifier, ToolDispatcher(create_academic_tool_registry(academic, exams)), context_provider=context_service,
    )
    identity = AgentIdentityContext(scope_key="synthetic-scope", verified=True, student_id=str(owner["_id"]))
    unverified = await agent.handle("Add an assignment", identity=AgentIdentityContext(scope_key="anon"), synthetic_input=True)
    assert unverified.status == "unauthorized"
    assert classifier.calls == 0

    pending_assignment = await agent.handle("Add my AI project", identity=identity, synthetic_input=True)
    assert pending_assignment.status == "confirmation_required"
    assert pending_assignment.confirmation_arguments["subject"] == "Artificial Intelligence"
    assignment_result = await agent.handle("CONFIRM", identity=identity, synthetic_input=True)
    assert assignment_result.tool_status == "success"
    assert assignment_result.result_data["item"]["title"] == "AI project"
    assert len(academic.repository.rows) == 1

    pending_exam = await agent.handle("Record my Computer Vision exam", identity=identity, synthetic_input=True)
    assert pending_exam.status == "confirmation_required"
    exam_result = await agent.handle("CONFIRM", identity=identity, synthetic_input=True)
    assert exam_result.tool_status == "success"
    assert exam_result.result_data["item"]["exam_time"] is None
    view = await agent.handle("Show upcoming exams", identity=identity, synthetic_input=True)
    assert view.tool_status == "success"
    assert len(view.result_data["items"]) == 1


@pytest.mark.anyio
async def test_agent_ambiguous_exam_reference_is_clarified_without_mutation():
    owner = student()
    _, _, _, academic, exams, context_service = setup_services(owner)
    await exams.add(str(owner["_id"]), ExamCreate(subject="Computer Vision", title="Vision final", exam_date="2026-12-30"), "exam-1")
    await exams.add(str(owner["_id"]), ExamCreate(subject="Computer Vision", title="Vision oral", exam_date="2026-12-30"), "exam-2")
    classifier = SequenceClassifier(AcademicIntentResult(
        intent=AcademicIntent.DELETE_EXAM,
        entities=AcademicEntities(exam_reference="Computer Vision"),
    ))
    agent = AgentOrchestrator(
        classifier, ToolDispatcher(create_academic_tool_registry(academic, exams)), context_provider=context_service,
    )
    identity = AgentIdentityContext(scope_key="scope", verified=True, student_id=str(owner["_id"]))
    result = await agent.handle("Delete the Computer Vision exam", identity=identity, synthetic_input=True)
    assert result.status == "clarification"
    assert "more than one" in result.message
    assert all(not row["is_deleted"] for row in exams.repository.rows)


@pytest.mark.anyio
async def test_tomorrows_exam_reference_resolves_from_verified_student_timezone():
    from zoneinfo import ZoneInfo

    owner = student(timezone_name="Asia/Kolkata")
    _, _, _, academic, exams, context_service = setup_services(owner)
    tomorrow = (datetime.now(ZoneInfo("Asia/Kolkata")).date() + timedelta(days=1))
    await exams.add(
        str(owner["_id"]), ExamCreate(subject="Computer Vision", title="Vision midterm", exam_date=tomorrow), "exam-tomorrow"
    )
    classifier = SequenceClassifier(AcademicIntentResult(
        intent=AcademicIntent.DELETE_EXAM,
        entities=AcademicEntities(exam_reference="tomorrow's exam"),
    ))
    agent = AgentOrchestrator(
        classifier, ToolDispatcher(create_academic_tool_registry(academic, exams)), context_provider=context_service,
    )
    identity = AgentIdentityContext(scope_key="scope", verified=True, student_id=str(owner["_id"]))
    pending = await agent.handle("Delete tomorrow's exam", identity=identity, synthetic_input=True)
    assert pending.status == "confirmation_required"
    assert pending.confirmation_arguments["reference"] == "Vision midterm"
    result = await agent.handle("CONFIRM", identity=identity, synthetic_input=True)
    assert result.tool_status == "success"
    assert exams.repository.rows[0]["is_deleted"] is True


@pytest.mark.anyio
async def test_agent_update_assignment_is_confirmed_and_scoped_to_resolved_context():
    owner = student()
    _, _, _, academic, exams, context_service = setup_services(owner)
    await academic.create(
        str(owner["_id"]), "assignment",
        AcademicRecordCreate(title="AI report", subject="Artificial Intelligence"), "initial-assignment",
    )
    classifier = SequenceClassifier(AcademicIntentResult(
        intent=AcademicIntent.UPDATE_ASSIGNMENT,
        entities=AcademicEntities(
            assignment_reference="my AI assignment", deadline_date=date(2026, 12, 31), priority="high",
        ),
    ))
    agent = AgentOrchestrator(
        classifier, ToolDispatcher(create_academic_tool_registry(academic, exams)), context_provider=context_service,
    )
    identity = AgentIdentityContext(scope_key="scope", verified=True, student_id=str(owner["_id"]))
    pending = await agent.handle("Move my AI report deadline to December 31 and set high priority", identity=identity, synthetic_input=True)
    assert pending.status == "confirmation_required"
    result = await agent.handle("CONFIRM", identity=identity, synthetic_input=True)
    assert result.tool_status == "success"
    assert result.result_data["item"]["due_date"] == "2026-12-31"
    assert result.result_data["item"]["priority"] == "high"


def test_academic_routes_are_not_registered_publicly():
    from fastapi.testclient import TestClient

    from app.main import app

    client = TestClient(app)
    assert client.get("/api/tasks").status_code == 404
    assert client.post("/api/academic/tasks").status_code == 404


@pytest.mark.anyio
async def test_database_failure_cannot_be_reported_as_success():
    owner = student()
    _, repo, _, academic, exams, context_service = setup_services(owner)
    repo.fail_create = True
    classifier = SequenceClassifier(AcademicIntentResult(
        intent=AcademicIntent.CREATE_TASK,
        entities=AcademicEntities(task_title="Read a chapter"),
    ))
    agent = AgentOrchestrator(
        classifier, ToolDispatcher(create_academic_tool_registry(academic, exams)), context_provider=context_service,
    )
    identity = AgentIdentityContext(scope_key="scope", verified=True, student_id=str(owner["_id"]))
    pending = await agent.handle("Add a task to read a chapter", identity=identity, synthetic_input=True)
    failed = await agent.handle("CONFIRM", identity=identity, synthetic_input=True)
    assert pending.status == "confirmation_required"
    assert failed.status == "error"
    assert failed.tool_status == "failed"
    assert failed.action_ready is False
    # Failure keeps the same confirmed operation available for a safe retry.
    assert agent.memory_store._items[agent._memory_key(identity)].pending_operation.operation_id == pending.confirmation_id
