"""MongoDB operations for student profiles."""

from datetime import datetime, timezone

from bson import ObjectId
from pymongo import ASCENDING

from app.services.phone_normalization import normalize_phone


class StudentRepository:
    def __init__(self, database):
        self.collection = database["students"]

    async def ensure_indexes(self) -> None:
        await self.collection.create_index([("phone_number", ASCENDING)], unique=True)
        await self.collection.create_index(
            [("registration_operation_id", ASCENDING)],
            unique=True,
            partialFilterExpression={"registration_operation_id": {"$type": "string"}},
            name="uq_student_registration_operation",
        )

    async def create_student(self, data: dict, *, registration_operation_id: str | None = None) -> dict:
        now = datetime.now(timezone.utc)
        document = {**data, "created_at": now, "updated_at": now}
        if registration_operation_id is not None:
            document["registration_operation_id"] = registration_operation_id
        result = await self.collection.insert_one(document)
        document["_id"] = result.inserted_id
        return document

    async def get_student_by_id(self, student_id: ObjectId) -> dict | None:
        return await self.collection.find_one({"_id": student_id})

    async def get_student_by_registration_operation_id(self, operation_id: str) -> dict | None:
        return await self.collection.find_one({"registration_operation_id": operation_id})

    async def get_student_by_phone(self, phone_number: str) -> dict | None:
        return await self.collection.find_one({"phone_number": normalize_phone(phone_number)})

    async def find_students_by_normalized_phone(self, phone_number: str) -> list[dict]:
        """Find at most two matching profiles to detect legacy duplicate ambiguity."""
        cursor = self.collection.find({"phone_number": normalize_phone(phone_number)})
        return await cursor.to_list(length=2)

    async def update_student(self, student_id: ObjectId, changes: dict) -> dict | None:
        if not changes:
            return await self.get_student_by_id(student_id)
        changes["updated_at"] = datetime.now(timezone.utc)
        await self.collection.update_one({"_id": student_id}, {"$set": changes})
        return await self.get_student_by_id(student_id)

    async def delete_student(self, student_id: ObjectId) -> bool:
        result = await self.collection.delete_one({"_id": student_id})
        return result.deleted_count == 1
