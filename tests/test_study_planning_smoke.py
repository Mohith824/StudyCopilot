"""Sanitized diagnostics for optional study planning MongoDB smoke."""

from pymongo.errors import DuplicateKeyError, OperationFailure, ServerSelectionTimeoutError

from scripts.test_study_planning import ContextFixture, sanitized_error, sanitized_location
from app.database.study_plan_repository import _is_plan_scope_duplicate
from app.database.study_plan_repository import StudyPlanConflict, StudyPlanRepository
from bson import ObjectId


def test_synthetic_context_source_identity_is_stable_across_preview_and_confirmation_reads():
    import asyncio

    async def run():
        fixture = ContextFixture(str(ObjectId()))
        first = await fixture.get_context(fixture.student_id)
        second = await fixture.get_context(fixture.student_id)
        assert first.tasks[0].source_record_id == second.tasks[0].source_record_id

    asyncio.run(run())


def test_mongo_timeout_diagnostic_names_timeout_without_connection_details():
    category, details = sanitized_error(ServerSelectionTimeoutError(
        "mongodb+srv://private-user:private-password@cluster.example/secret?token=abc"
    ))
    assert category == "ServerSelectionTimeoutError"
    assert "15000 ms" in details
    assert "private-password" not in details
    assert "cluster.example" not in details


def test_mongo_operation_failure_uses_error_code_not_server_message():
    exc = OperationFailure("password=private-value mongodb://user:pass@host/db", code=13)
    category, details = sanitized_error(exc)
    assert category == "OperationFailure"
    assert "code 13" in details
    assert "private-value" not in details
    assert "user:pass" not in details


def test_duplicate_key_is_only_considered_plan_conflict_for_exact_owner_scope_index():
    expected = DuplicateKeyError("duplicate", details={"keyPattern": {"student_id": 1, "period": 1, "start_date": 1}})
    unrelated = DuplicateKeyError("duplicate", details={"keyPattern": {"other_unique": 1}})
    assert _is_plan_scope_duplicate(expected)
    assert not _is_plan_scope_duplicate(unrelated)


def test_plan_conflict_diagnostic_keeps_safe_conflict_code():
    category, details = sanitized_error(StudyPlanConflict("source_context_changed_after_preview"))
    assert category == "StudyPlanConflict"
    assert "source_context_changed_after_preview" in details


def test_key_error_diagnostic_reports_safe_key_and_source_location_only():
    def failing_operation():
        private_record_key = "student@example.test"
        {}[private_record_key]

    try:
        failing_operation()
    except KeyError as exc:
        location = sanitized_location(exc)
    assert "file=test_study_planning_smoke.py" in location
    assert "function=failing_operation" in location
    assert "line=" in location
    assert "missing_key=[redacted]" in location
    assert "student@example.test" not in location


def test_key_error_diagnostic_discloses_allowlisted_contract_key():
    category, details = sanitized_error(KeyError("current"))
    assert category == "KeyError"
    assert "missing dictionary key 'current'" in details


class MongoOperationDouble:
    """Captures the Mongo filters/options the repository sends, not service semantics."""

    def __init__(self, *, fail=None):
        self.calls = []
        self.fail = fail

    async def create_index(self, keys, **kwargs):
        self.calls.append(("create_index", keys, kwargs))
        return kwargs["name"]

    async def find_one(self, query):
        self.calls.append(("find_one", query))
        return None

    async def find_one_and_update(self, query, update, **kwargs):
        self.calls.append(("find_one_and_update", query, update, kwargs))
        if self.fail:
            raise self.fail
        return {"current": update[0]["$set"]["current"]}


class MongoDatabaseDouble:
    def __init__(self, collection):
        self.collection = collection

    def __getitem__(self, name):
        assert name == "study_plans"
        return self.collection


def plan_payload(expected_plan_version=0):
    return {
        "expected_plan_version": expected_plan_version, "expected_state_version": 0,
        "plan": {"plan_id": "plan-1", "plan_version": expected_plan_version + 1,
                 "period": "daily", "start_date": "2035-01-01", "operation_digest": "digest-1"},
    }


def test_initial_mongo_upsert_keeps_version_zero_filter_and_owner_scope_unique_index():
    import asyncio

    async def run():
        collection = MongoOperationDouble()
        repository = StudyPlanRepository(MongoDatabaseDouble(collection))
        await repository.ensure_indexes()
        saved = await repository.save_preview("65a1b2c3d4e5f60718293a4b", plan_payload(), "confirm-1")
        index = collection.calls[0]
        assert index[0] == "create_index"
        assert index[2]["unique"] is True
        assert [key for key, direction in index[1]] == ["student_id", "period", "start_date"]
        update = next(call for call in collection.calls if call[0] == "find_one_and_update")
        assert update[1]["plan_version"] == 0
        assert update[1]["state_version"] == 0
        assert update[3]["upsert"] is True
        assert update[3]["return_document"] is not None
        assert saved["current"]["plan_id"] == "plan-1"

    asyncio.run(run())


def test_unrelated_mongo_failure_propagates_instead_of_becoming_plan_conflict():
    import asyncio

    async def run():
        failure = OperationFailure("database failure", code=91)
        collection = MongoOperationDouble(fail=failure)
        repository = StudyPlanRepository(MongoDatabaseDouble(collection))
        try:
            await repository.save_preview("65a1b2c3d4e5f60718293a4b", plan_payload(), "confirm-1")
        except OperationFailure as exc:
            assert exc.code == 91
        else:
            raise AssertionError("MongoDB error was unexpectedly swallowed")

    asyncio.run(run())


def test_safe_value_error_detail_redacts_uri_and_secret_values():
    category, details = sanitized_error(ValueError(
        "invalid setting for mongodb://user:private@cluster/db password=secret-value"
    ))
    assert category == "ValueError"
    assert "mongodb://[redacted]" in details
    assert "private@cluster" not in details
    assert "secret-value" not in details
