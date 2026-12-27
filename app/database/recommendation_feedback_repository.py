"""Owner-scoped, optimistic persistence for recommendation feedback."""

from datetime import datetime, timezone
from bson import ObjectId
from pymongo import ASCENDING, ReturnDocument
from pymongo.errors import DuplicateKeyError

from app.schemas.adaptive_learning import RecommendationFeedback


class RecommendationFeedbackConflict(Exception):
    """Feedback update is stale or a concurrent insert won."""


class RecommendationFeedbackRepository:
    def __init__(self, database):
        self.collection = database["student_recommendation_feedback"]

    async def ensure_indexes(self):
        await self.collection.create_index([("student_id", ASCENDING), ("recommendation_id", ASCENDING)],
                                          unique=True, name="uq_recommendation_feedback_owner_id")

    async def get(self, student_id: str, recommendation_id: str):
        row = await self.collection.find_one({"student_id": _owner(student_id), "recommendation_id": recommendation_id})
        return _model(row) if row else None

    async def list_for_student(self, student_id: str, recommendation_ids: list[str]):
        if not recommendation_ids:
            return {}
        rows = await self.collection.find({"student_id": _owner(student_id),
            "recommendation_id": {"$in": recommendation_ids}}).to_list(length=min(len(recommendation_ids), 500))
        return {row["recommendation_id"]: _model(row) for row in rows}

    async def save(self, student_id: str, recommendation_id: str, action: str, correction: str | None,
                   *, expected_version: int | None = None) -> RecommendationFeedback:
        owner = _owner(student_id)
        now = datetime.now(timezone.utc)
        selector = {"student_id": owner, "recommendation_id": recommendation_id}
        current = await self.collection.find_one(selector)
        if current is None:
            if expected_version not in (None, 0):
                raise RecommendationFeedbackConflict("stale_feedback_version")
            document = {**selector, "action": action, "correction": correction,
                        "state_version": 0, "updated_at": now}
            try:
                await self.collection.insert_one(document)
            except DuplicateKeyError:
                raise RecommendationFeedbackConflict("concurrent_feedback_insert") from None
            return _model(document)
        if expected_version is None or current.get("state_version") != expected_version:
            raise RecommendationFeedbackConflict("stale_feedback_version")
        updated = await self.collection.find_one_and_update(
            {**selector, "state_version": expected_version},
            {"$set": {"action": action, "correction": correction, "updated_at": now},
             "$inc": {"state_version": 1}},
            return_document=ReturnDocument.AFTER,
        )
        if updated is None:
            raise RecommendationFeedbackConflict("concurrent_feedback_update")
        return _model(updated)


def _owner(student_id: str) -> ObjectId:
    if not ObjectId.is_valid(student_id):
        raise ValueError("verified student identifier is invalid")
    return ObjectId(student_id)


def _model(row: dict) -> RecommendationFeedback:
    payload = {key: value for key, value in row.items() if key != "_id"}
    payload["student_id"] = str(payload["student_id"])
    return RecommendationFeedback.model_validate(payload)
