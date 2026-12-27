"""Atomic owner-scoped persistence for current and historical study plans."""

from datetime import date

from bson import ObjectId
from pymongo import ASCENDING, ReturnDocument
from pymongo.errors import DuplicateKeyError


class StudyPlanConflict(Exception):
    """Expected stale, conflicting, or malformed optimistic plan operation."""

    def __init__(self, code: str = "optimistic_conflict"):
        self.code = code
        super().__init__(code)


class StudyPlanRepository:
    def __init__(self, database):
        self.collection = database["study_plans"]

    async def ensure_indexes(self):
        await self.collection.create_index(
            [("student_id", ASCENDING), ("period", ASCENDING), ("start_date", ASCENDING)],
            unique=True, name="uq_study_plan_owner_period_start",
        )

    async def get(self, student_id: str, period: str, start_date: date) -> dict | None:
        if not ObjectId.is_valid(student_id):
            return None
        return await self.collection.find_one({
            "student_id": ObjectId(student_id), "period": period,
            "start_date": start_date.isoformat(),
        })

    async def list_for_student(self, student_id: str, limit: int = 100):
        if not ObjectId.is_valid(student_id):
            return []
        return await self.collection.find({"student_id": ObjectId(student_id)}).limit(limit).to_list(length=limit)

    async def save_preview(self, student_id: str, preview: dict, operation_id: str) -> dict:
        if not ObjectId.is_valid(student_id) or not operation_id:
            raise StudyPlanConflict("invalid_owner_or_operation")
        plan = preview["plan"]
        selector = {
            "student_id": ObjectId(student_id), "period": plan["period"],
            "start_date": plan["start_date"],
        }
        digest = plan["operation_digest"]
        previous = await self.collection.find_one({**selector, "applied_operations.operation_id": operation_id})
        if previous is not None:
            match = next((x for x in previous.get("applied_operations", []) if x.get("operation_id") == operation_id), None)
            if match and match.get("digest") == digest:
                return previous
            raise StudyPlanConflict("idempotency_key_reused")
        expected = {"plan_version": preview["expected_plan_version"], "state_version": preview["expected_state_version"]}
        plan["operation_id"] = operation_id
        # Pipeline update permits keeping history empty on initial insert and appending old current on replace.
        pipeline = [{"$set": {
            **selector,
            "plan_id": plan["plan_id"],
            "plan_version": plan["plan_version"],
            "state_version": {"$ifNull": ["$state_version", 0]},
            "history": {"$cond": [{"$ifNull": ["$current", False]}, {"$concatArrays": [{"$ifNull": ["$history", []]}, ["$current"]]}, {"$ifNull": ["$history", []]}]},
            "current": plan,
            "applied_operations": {"$concatArrays": [{"$ifNull": ["$applied_operations", []]}, [{"operation_id": operation_id, "digest": digest}]]},
            "applied_session_operations": {"$ifNull": ["$applied_session_operations", []]},
        }}]
        try:
            changed = await self.collection.find_one_and_update(
                {**selector, **expected, "applied_operations.operation_id": {"$ne": operation_id}},
                pipeline, upsert=preview["expected_plan_version"] == 0,
                return_document=ReturnDocument.AFTER,
            )
        except DuplicateKeyError as exc:
            previous = await self.collection.find_one({**selector, "applied_operations.operation_id": operation_id})
            if previous:
                match = next((x for x in previous.get("applied_operations", []) if x.get("operation_id") == operation_id), None)
                if match and match.get("digest") == digest:
                    return previous
            if _is_plan_scope_duplicate(exc):
                raise StudyPlanConflict("concurrent_initial_plan_insert") from None
            raise
        if changed is None:
            previous = await self.collection.find_one({**selector, "applied_operations.operation_id": operation_id})
            if previous:
                match = next((x for x in previous.get("applied_operations", []) if x.get("operation_id") == operation_id), None)
                if match and match.get("digest") == digest:
                    return previous
            raise StudyPlanConflict("stale_plan_version_or_operation_conflict")
        return changed

    async def update_session(self, student_id: str, selector: dict, expected_state_version: int,
                             operation_id: str, session_id: str, changes: dict) -> dict | None:
        if not ObjectId.is_valid(student_id):
            return None
        query = {
            "student_id": ObjectId(student_id), "period": selector["period"],
            "start_date": selector["start_date"], "plan_version": selector["plan_version"],
            "state_version": expected_state_version,
            "applied_session_operations": {"$ne": operation_id},
            "current.sessions.session_id": session_id,
        }
        return await self.collection.find_one_and_update(
            query,
            {"$set": {**{f"current.sessions.$.{key}": value for key, value in changes.items()},
                       "state_version": expected_state_version + 1},
             "$addToSet": {"applied_session_operations": operation_id}},
            return_document=ReturnDocument.AFTER,
        )


def _is_plan_scope_duplicate(exc: DuplicateKeyError) -> bool:
    """Only classify a duplicate on our owner/period/start index as plan conflict."""
    details = getattr(exc, "details", None)
    if not isinstance(details, dict):
        return False
    pattern = details.get("keyPattern")
    return isinstance(pattern, dict) and set(pattern) == {"student_id", "period", "start_date"}
