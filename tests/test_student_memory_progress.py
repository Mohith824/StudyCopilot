from datetime import date, datetime, timedelta, timezone
import pytest
from bson import ObjectId
from pydantic import ValidationError

from app.ai.academic_tools import create_academic_tool_registry
from app.ai.tool_registry import ToolDispatcher, ToolExecutionContext
from app.schemas.academic import AcademicRecordResponse
from app.schemas.ai_agent import ProgressArgs
from app.schemas.student_memory import StudentMemoryCreate
from app.schemas.ai_agent import AgentConversationMemory, PendingAgentOperation
from app.services.student_memory_service import StudentMemoryService
from app.services.student_progress_service import StudentProgressService
from app.services.mongo_agent_memory_store import MongoAgentMemoryStore
from app.database.student_memory_repository import MemoryConflict
from app.database.student_memory_repository import StudentMemoryRepository


OWNER = ObjectId("65a000000000000000000001")
OTHER = ObjectId("65a000000000000000000002")
NOW = datetime(2035, 2, 12, 4, 30, tzinfo=timezone.utc)


class MemoryRepo:
    def __init__(self): self.entries = {}; self.calls = []
    async def create_fact(self, owner, entry):
        self.calls.append((owner, "create"))
        key = (owner, entry.kind, entry.source_reference)
        if key not in self.entries: self.entries[key] = entry
        return self.entries[key]
    async def prune_facts(self, owner, *, maximum):
        self.calls.append((owner, "prune", maximum))
    async def list_facts(self, owner, *, now, limit):
        return [e for (o, _, _), e in self.entries.items() if o == owner and (e.expires_at is None or e.expires_at > now)][:limit]
    async def correct_fact(self, owner, memory_id, expected_version, changes):
        for key, entry in list(self.entries.items()):
            if key[0] == owner and entry.memory_id == memory_id and entry.state_version == expected_version:
                updated = entry.model_copy(update={**changes, "state_version": expected_version + 1, "updated_at": NOW})
                self.entries[key] = updated
                return updated
        raise MemoryConflict("stale_or_missing_memory")
    async def delete_fact(self, owner, memory_id):
        for key, entry in list(self.entries.items()):
            if key[0] == owner and entry.memory_id == memory_id:
                del self.entries[key]; return True
        return False


def memory_service(repo=None):
    return StudentMemoryService(repo or MemoryRepo(), retention_days=30, maximum_entries=3,
        context_limit=2, clock=lambda: NOW)


class ConversationRepo:
    def __init__(self): self.rows = {}
    async def get_conversation(self, owner, scope): return self.rows.get((owner, scope))
    async def save_conversation(self, owner, scope, *, expected_version, document, expires_at, now):
        key = (owner, scope); old = self.rows.get(key)
        if old is None:
            if expected_version != 0: raise RuntimeError("stale")
            version = 1
        else:
            if expected_version != old["state_version"]: raise RuntimeError("stale")
            version = expected_version + 1
        self.rows[key] = {**document, "student_id": ObjectId(owner), "scope_hash": scope,
                          "state_version": version, "updated_at": now, "expires_at": expires_at}
        return self.rows[key]


class MongoFactCollection:
    """Small async collection double preserving Mongo BSON _id/owner structure."""
    def __init__(self): self.rows = {}
    async def update_one(self, selector, update, *, upsert):
        key = (selector["student_id"], selector["dedupe_key"])
        if key not in self.rows and upsert:
            self.rows[key] = {**update["$setOnInsert"], "_id": ObjectId()}
    async def find_one(self, selector):
        return next((row.copy() for row in self.rows.values()
                     if all(row.get(key) == value for key, value in selector.items())), None)
    def find(self, selector):
        return MongoFactCursor([row.copy() for row in self.rows.values()
                                if row.get("student_id") == selector.get("student_id")])


class MongoFactCursor:
    def __init__(self, rows): self.rows = rows
    def sort(self, *_args): return self
    def limit(self, count): self.rows = self.rows[:count]; return self
    async def to_list(self, length): return self.rows[:length]


class MongoMemoryDatabase:
    def __init__(self): self.facts = MongoFactCollection(); self.conversations = object()
    def __getitem__(self, name):
        return self.facts if name == "student_memory_facts" else self.conversations


@pytest.mark.anyio
async def test_memory_repository_converts_realistic_bson_owner_id_without_weakening_schema():
    repository = StudentMemoryRepository(MongoMemoryDatabase())
    entry = StudentMemoryCreate(kind="learning_preference", value="Synthetic diagrams", source_reference="source-1")
    from app.schemas.student_memory import StudentMemoryEntry
    stored_shape = StudentMemoryEntry(memory_id="fixture-memory", student_id=str(OWNER), kind=entry.kind,
        value=entry.value, provenance=entry.provenance, source_reference=entry.source_reference,
        created_at=NOW, updated_at=NOW, expires_at=NOW+timedelta(days=2))
    saved = await repository.create_fact(str(OWNER), stored_shape)
    assert saved.student_id == str(OWNER)
    assert isinstance(next(iter(repository.facts.rows.values()))["student_id"], ObjectId)
    listed = await repository.list_facts(str(OWNER), now=NOW, limit=8)
    assert len(listed) == 1 and listed[0].student_id == str(OWNER)


@pytest.mark.anyio
async def test_mongo_agent_memory_store_persists_pending_clarification_across_restart_and_checks_version():
    repo = ConversationRepo()
    store = MongoAgentMemoryStore(repo, clock=lambda: NOW)
    memory = AgentConversationMemory(student_id=str(OWNER), updated_at=NOW,
        pending_operation=PendingAgentOperation(tool_name="add_assignment", arguments={"subject": "Synthetic AI"},
            missing_fields=["title"], student_id=str(OWNER), expires_at=NOW+timedelta(minutes=2)))
    await store.save("opaque-scope", memory)
    assert memory.state_version == 1
    restarted = MongoAgentMemoryStore(repo, clock=lambda: NOW)
    loaded = await restarted.get("opaque-scope", student_id=str(OWNER))
    assert loaded.pending_operation.missing_fields == ["title"]
    stale = loaded.model_copy(deep=True)
    await restarted.save("opaque-scope", loaded)
    with pytest.raises(RuntimeError, match="stale"):
        await restarted.save("opaque-scope", stale)


@pytest.mark.anyio
async def test_memory_creation_is_student_scoped_deduplicated_and_bounded():
    repo = MemoryRepo(); svc = memory_service(repo)
    fact = StudentMemoryCreate(kind="difficult_subject", value="Needs more practice", subject="Synthetic AI",
        source_reference="student-said:msg-1")
    first = await svc.remember(str(OWNER), fact)
    duplicate = await svc.remember(str(OWNER), fact)
    other = await svc.remember(str(OTHER), fact)
    assert first.memory_id == duplicate.memory_id
    assert first.memory_id != other.memory_id
    assert first.provenance == "explicit_student" and first.expires_at == NOW + timedelta(days=30)
    assert all(call[0] in {str(OWNER), str(OTHER)} for call in repo.calls)


@pytest.mark.anyio
async def test_memory_retrieval_is_bounded_relevance_ranked_and_survives_service_restart():
    repo = MemoryRepo(); first = memory_service(repo)
    await first.remember(str(OWNER), StudentMemoryCreate(kind="academic_goal", value="Pass biology", subject="Biology", source_reference="goal-1"))
    await first.remember(str(OWNER), StudentMemoryCreate(kind="learning_preference", value="Use worked examples", subject="Biology", source_reference="pref-1"))
    restarted = memory_service(repo)
    rows = await restarted.retrieve(str(OWNER), query="biology", limit=20)
    assert len(rows) == 2
    assert rows[0].subject == "Biology"
    assert await restarted.retrieve(str(OTHER)) == []


@pytest.mark.anyio
async def test_memory_correction_deletion_expiration_and_derived_provenance():
    repo = MemoryRepo(); svc = memory_service(repo)
    derived = StudentMemoryCreate(kind="preferred_study_duration", value="Observed short study blocks", duration_minutes=25,
        provenance="derived_behavior", confidence=.7, source_reference="observation-1")
    saved = await svc.remember(str(OWNER), derived)
    corrected = await svc.correct(str(OWNER), saved.memory_id, expected_version=0, changes={"duration_minutes": 30})
    assert corrected.duration_minutes == 30 and corrected.state_version == 1
    with pytest.raises(MemoryConflict):
        await svc.correct(str(OWNER), saved.memory_id, expected_version=0, changes={"value": "stale"})
    assert not await svc.delete(str(OTHER), saved.memory_id)
    assert await svc.delete(str(OWNER), saved.memory_id)
    expiring = StudentMemoryCreate(kind="relevant_context", value="Old context", source_reference="old-1",
                                   expires_at=NOW + timedelta(seconds=1))
    await svc.remember(str(OWNER), expiring)
    later = StudentMemoryService(repo, clock=lambda: NOW + timedelta(seconds=2))
    assert await later.retrieve(str(OWNER)) == []


@pytest.mark.anyio
async def test_memory_database_failures_are_not_converted_to_empty_context():
    class BrokenRepo(MemoryRepo):
        async def list_facts(self, *_args, **_kwargs):
            raise ConnectionError("synthetic database outage")

    with pytest.raises(ConnectionError, match="synthetic database outage"):
        await memory_service(BrokenRepo()).retrieve(str(OWNER))


class Students:
    async def get_student_by_id(self, owner):
        assert owner == OWNER
        return {"_id": owner, "timezone": "Asia/Kolkata"}


def rec(rid, kind, *, due, status="pending", completed_at=None, estimate=60):
    return AcademicRecordResponse(id=rid, student_id=str(OWNER), record_type=kind, title=f"Synthetic {rid}",
        description=None, subject="Synthetic AI", due_date=due, due_time=None, estimated_study_minutes=estimate,
        priority="medium", status=status, created_at=NOW-timedelta(days=10), updated_at=NOW,
        completed_at=completed_at, is_deleted=False)


class Academics:
    def __init__(self, rows): self.rows = rows
    async def list(self, owner, kind, **kwargs):
        assert owner == str(OWNER)
        return self.rows.get(kind, [])


class Plans:
    def __init__(self, docs): self.docs = docs
    async def list_for_student(self, owner, limit=1000):
        assert owner == str(OWNER)
        return self.docs


@pytest.mark.anyio
async def test_progress_daily_timezone_boundaries_task_rates_and_plan_history_dedupe():
    completed = NOW - timedelta(hours=1)
    task = rec("task-1", "task", due=date(2035, 2, 12), status="completed", completed_at=completed)
    assignment = rec("assignment-1", "assignment", due=date(2035, 2, 12), status="pending")
    session = {"session_id": "s1", "source_record_id": "task-1", "subject": "Synthetic AI",
        "starts_at": NOW.isoformat(), "planned_duration_minutes": 45, "state": "completed",
        "actual_completed_minutes": 30, "completed_at": completed.isoformat()}
    plans = Plans([{"current": {"sessions": [session]}, "history": [{"sessions": [dict(session, state="pending", actual_completed_minutes=None)]}]}])
    service = StudentProgressService(Students(), Academics({"task": [task], "assignment": [assignment]}), plans,
        clock=lambda: NOW)
    result = await service.report(str(OWNER), "daily")
    assert result.period_start == date(2035, 2, 12) and result.timezone == "Asia/Kolkata"
    assert result.completed_tasks == 1 and result.pending_assignments == 1
    assert (result.completion_rate_numerator, result.completion_rate_denominator, result.completion_rate_percent) == (1, 2, 50.0)
    assert result.planned_study_minutes == 45 and result.actual_logged_study_minutes == 30
    assert result.completed_sessions == 1 and result.consistency_active_days == 1
    assert result.duration_comparisons[0].actual_logged_minutes == 30


@pytest.mark.anyio
async def test_progress_weekly_streak_missing_data_and_cross_student_scope():
    completed = NOW - timedelta(days=1)
    task = rec("legacy", "task", due=date(2035, 2, 12), status="completed", completed_at=None)
    session = {"session_id": "old", "subject": "Synthetic AI", "starts_at": (NOW-timedelta(days=1)).isoformat(),
        "planned_duration_minutes": 20, "state": "completed", "actual_completed_minutes": None,
        "completed_at": completed.isoformat()}
    service = StudentProgressService(Students(), Academics({"task": [task], "assignment": []}),
        Plans([{"current": {"sessions": [session]}, "history": [{"sessions": [session]}]}]), clock=lambda: NOW)
    result = await service.report(str(OWNER), "weekly")
    assert result.completion_rate_percent is None and not result.completion_rate_data_complete
    assert result.completed_sessions == 0 and result.actual_logged_study_minutes is None
    assert result.longest_streak_days == 1 and result.current_streak_days == 0
    assert any("completion rate is unavailable" in item for item in result.data_limitations)


@pytest.mark.anyio
async def test_progress_monthly_boundaries_and_tool_uses_only_verified_context_owner():
    service = StudentProgressService(Students(), Academics({"task": [], "assignment": []}), Plans([]), clock=lambda: NOW)
    report = await service.report(str(OWNER), "monthly")
    assert report.period_start == date(2035, 2, 1) and report.period_end == date(2035, 2, 12)
    registry = create_academic_tool_registry(None, None, progress_service=service)
    result = await ToolDispatcher(registry).dispatch("view_progress", {"period": "daily"},
        execution_context=ToolExecutionContext(str(OWNER), True, "request"))
    assert result.output.status == "success" and result.output.progress.period == "daily"
    denied = await ToolDispatcher(registry).dispatch("view_progress", {"period": "daily"},
        execution_context=ToolExecutionContext(str(OTHER), False, "request"))
    assert denied.output.status == "denied"


@pytest.mark.anyio
async def test_historical_completion_rate_uses_only_fully_elapsed_local_dates_and_missing_data_is_unknown():
    rows = {"task": [
        rec("past-done", "task", due=date(2035, 2, 11), status="completed", completed_at=NOW-timedelta(hours=20)),
        rec("past-open", "task", due=date(2035, 2, 10), status="pending"),
        rec("today", "task", due=date(2035, 2, 12), status="pending"),
    ], "assignment": []}
    service = StudentProgressService(Students(), Academics(rows), Plans([]), clock=lambda: NOW)
    rate = await service.historical_completion_rate(str(OWNER), days=30)
    assert rate == {"numerator": 1, "denominator": 2, "percent": 50.0}
    rows["task"].append(rec("legacy", "task", due=date(2035, 2, 9), status="completed", completed_at=None))
    assert await service.historical_completion_rate(str(OWNER), days=30) is None


def test_progress_contract_rejects_unknown_period_and_memory_rejects_unproven_derived_fact():
    with pytest.raises(ValidationError): ProgressArgs(period="semester")
    with pytest.raises(ValidationError): StudentMemoryCreate(kind="academic_goal", value="goal", provenance="derived_behavior", source_reference="src")

