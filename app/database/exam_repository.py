"""Asynchronous, student-scoped persistence for exams."""

from datetime import datetime, timezone
import re

from bson import ObjectId
from pymongo import ASCENDING, DESCENDING, ReturnDocument


class ExamRepository:
    def __init__(self, database):
        self.collection = database["exams"]

    async def ensure_indexes(self) -> None:
        await self.collection.create_index(
            [("student_id", ASCENDING), ("exam_date", ASCENDING), ("is_deleted", ASCENDING)],
            name="ix_exam_owner_date_active",
        )
        await self.collection.create_index(
            [("student_id", ASCENDING), ("subject", ASCENDING), ("exam_date", ASCENDING)],
            name="ix_exam_owner_subject_date",
        )
        await self.collection.create_index(
            [("student_id", ASCENDING), ("operation_id", ASCENDING)],
            unique=True,
            partialFilterExpression={"operation_id": {"$type": "string"}},
            name="uq_exam_owner_operation",
        )

    async def create(self, document: dict) -> dict:
        await self.collection.insert_one(document)
        return document

    async def get_by_operation(self, student_id: ObjectId, operation_id: str) -> dict | None:
        return await self.collection.find_one({"student_id": student_id, "operation_id": operation_id})

    async def list_exams(self, query: dict, *, limit: int = 100) -> list[dict]:
        cursor = self.collection.find(query).sort(
            [("exam_date", ASCENDING), ("created_at", DESCENDING)]
        ).limit(limit)
        return await cursor.to_list(length=limit)

    async def find_reference(self, query: dict, reference: str) -> list[dict]:
        pattern = re.escape(reference.strip())
        return await self.collection.find(
            {**query, "$or": [
                {"title": {"$regex": f"^{pattern}$", "$options": "i"}},
                {"subject": {"$regex": f"^{pattern}$", "$options": "i"}},
            ]}
        ).limit(2).to_list(length=2)

    async def update(self, query: dict, changes: dict, operation_id: str) -> dict | None:
        now = datetime.now(timezone.utc)
        updated = await self.collection.find_one_and_update(
            {**query, "applied_operation_ids": {"$ne": operation_id}},
            {
                "$set": {**changes, "updated_at": now},
                "$addToSet": {"applied_operation_ids": operation_id},
            },
            return_document=ReturnDocument.AFTER,
        )
        if updated is not None:
            return updated
        return await self.collection.find_one({**query, "applied_operation_ids": operation_id})

    async def soft_delete(self, query: dict, operation_id: str) -> dict | None:
        now = datetime.now(timezone.utc)
        changed = await self.collection.find_one_and_update(
            {**query, "is_deleted": {"$ne": True}},
            {
                "$set": {"is_deleted": True, "deleted_at": now, "updated_at": now},
                "$addToSet": {"applied_operation_ids": operation_id},
            },
            return_document=ReturnDocument.AFTER,
        )
        if changed is not None:
            return changed
        return await self.collection.find_one({**query, "is_deleted": True, "applied_operation_ids": operation_id})
