"""Asynchronous persistence for tasks and assignments."""

from datetime import datetime, timezone

from bson import ObjectId
from pymongo import ASCENDING, DESCENDING, ReturnDocument
from pymongo.errors import DuplicateKeyError


class AcademicRecordRepository:
    def __init__(self, database):
        self.collection = database["academic_records"]

    async def ensure_indexes(self) -> None:
        await self.collection.create_index(
            [("student_id", ASCENDING), ("record_type", ASCENDING), ("status", ASCENDING), ("is_deleted", ASCENDING)],
            name="ix_academic_owner_type_status",
        )
        await self.collection.create_index(
            [("student_id", ASCENDING), ("record_type", ASCENDING), ("due_date", ASCENDING)],
            name="ix_academic_owner_type_deadline",
        )
        await self.collection.create_index(
            [("student_id", ASCENDING), ("record_type", ASCENDING), ("subject", ASCENDING), ("due_date", ASCENDING)],
            name="ix_academic_owner_subject_deadline",
        )
        await self.collection.create_index(
            [("student_id", ASCENDING), ("operation_id", ASCENDING)],
            unique=True,
            partialFilterExpression={"operation_id": {"$type": "string"}},
            name="uq_academic_owner_operation",
        )

    async def create(self, document: dict) -> dict:
        await self.collection.insert_one(document)
        return document

    async def get_by_operation(self, student_id: ObjectId, operation_id: str) -> dict | None:
        return await self.collection.find_one({"student_id": student_id, "operation_id": operation_id})

    async def list_records(self, query: dict, *, limit: int = 100) -> list[dict]:
        cursor = self.collection.find(query).sort(
            [("due_date", ASCENDING), ("created_at", DESCENDING)]
        ).limit(limit)
        return await cursor.to_list(length=limit)

    async def find_reference(self, query: dict, reference: str) -> list[dict]:
        return await self.collection.find(
            {**query, "title": {"$regex": f"^{_escape(reference)}$", "$options": "i"}}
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

    async def complete(self, query: dict, operation_id: str) -> dict | None:
        now = datetime.now(timezone.utc)
        changed = await self.collection.find_one_and_update(
            {
                **query, "status": {"$ne": "completed"}, "is_deleted": {"$ne": True},
                "applied_operation_ids": {"$ne": operation_id},
            },
            {
                "$set": {"status": "completed", "completed_at": now, "updated_at": now},
                "$addToSet": {"applied_operation_ids": operation_id},
            },
            return_document=ReturnDocument.AFTER,
        )
        if changed is not None:
            return changed
        current = await self.collection.find_one({**query, "is_deleted": {"$ne": True}})
        return current if current and current.get("status") == "completed" else None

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
        # Soft deletion leaves a tombstone. Replaying the same operation is safely
        # acknowledged without deleting or mutating a second record.
        return await self.collection.find_one({**query, "is_deleted": True, "applied_operation_ids": operation_id})


class DuplicateAcademicOperation(Exception):
    """A durable idempotency key was reused with different operation arguments."""


def _escape(value: str) -> str:
    import re

    return re.escape(value.strip())
