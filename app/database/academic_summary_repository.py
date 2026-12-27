"""Owner-scoped summary snapshots used for scheduler idempotency and audit."""

from datetime import datetime, timezone

from bson import ObjectId
from pymongo import ASCENDING, ReturnDocument
from pymongo.errors import DuplicateKeyError


class AcademicSummaryRepository:
    def __init__(self, database):
        self.collection = database["academic_summaries"]

    async def ensure_indexes(self):
        await self.collection.create_index(
            [("student_id", ASCENDING), ("summary_type", ASCENDING), ("period_start", ASCENDING)],
            unique=True, name="uq_academic_summary_owner_type_period",
        )
        await self.collection.create_index(
            [("student_id", ASCENDING), ("created_at", ASCENDING)], name="ix_academic_summary_owner_created",
        )

    async def get(self, student_id: str, summary_id: str):
        if not ObjectId.is_valid(student_id):
            return None
        return await self.collection.find_one({"student_id": ObjectId(student_id), "summary_id": summary_id})

    async def get_period(self, student_id: str, summary_type: str, period_start):
        if not ObjectId.is_valid(student_id):
            return None
        return await self.collection.find_one({"student_id": ObjectId(student_id), "summary_type": summary_type,
                                               "period_start": period_start.isoformat()})

    async def create_once(self, document: dict):
        query = {"student_id": document["student_id"], "summary_type": document["summary_type"],
                 "period_start": document["period_start"]}
        try:
            saved = await self.collection.find_one_and_update(
                query, {"$setOnInsert": document}, upsert=True, return_document=ReturnDocument.AFTER,
            )
            return saved, saved.get("summary_id") == document["summary_id"]
        except DuplicateKeyError:
            saved = await self.collection.find_one(query)
            if saved is None:
                raise
            return saved, False

    async def set_status(self, student_id: str, summary_id: str, status: str, reason: str | None = None):
        if status not in {"queued", "suppressed", "accepted", "delivered", "failed", "expired"}:
            raise ValueError("unsupported academic summary status")
        allowed = {
            "queued": ["generated"],
            "suppressed": ["generated", "queued"],
            "accepted": ["queued"],
            "delivered": ["queued", "accepted"],
            "failed": ["queued", "accepted"],
            "expired": ["generated"],
        }[status]
        if not ObjectId.is_valid(student_id):
            return None
        return await self.collection.update_one(
            {"student_id": ObjectId(student_id), "summary_id": summary_id, "status": {"$in": allowed}},
            {"$set": {"status": status, "suppression_reason": reason,
                      "updated_at": datetime.now(timezone.utc)}},
        )
