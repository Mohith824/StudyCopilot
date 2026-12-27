"""Owner-scoped durable memory and bounded agent conversation persistence."""

from datetime import datetime, timezone
from hashlib import sha256
from bson import ObjectId
from pymongo import ASCENDING, DESCENDING, ReturnDocument
from pymongo.errors import DuplicateKeyError

from app.schemas.student_memory import StudentMemoryEntry


class MemoryConflict(Exception):
    """A memory update used a stale version or conflicting idempotency key."""


class StudentMemoryRepository:
    def __init__(self, database):
        self.facts = database["student_memory_facts"]
        self.conversations = database["student_agent_memory"]

    async def ensure_indexes(self):
        await self.facts.create_index([("student_id", ASCENDING), ("dedupe_key", ASCENDING)], unique=True,
                                      name="uq_student_memory_owner_dedupe")
        await self.facts.create_index([("student_id", ASCENDING), ("updated_at", DESCENDING)],
                                      name="ix_student_memory_owner_recency")
        await self.facts.create_index([("expires_at", ASCENDING)], expireAfterSeconds=0,
                                      name="ttl_student_memory_expiration", partialFilterExpression={"expires_at": {"$type": "date"}})
        await self.conversations.create_index([("student_id", ASCENDING), ("scope_hash", ASCENDING)], unique=True,
                                              name="uq_agent_memory_owner_scope")
        await self.conversations.create_index([("expires_at", ASCENDING)], expireAfterSeconds=0,
                                              name="ttl_agent_memory_expiration")

    async def create_fact(self, student_id: str, entry: StudentMemoryEntry) -> StudentMemoryEntry:
        owner = _owner(student_id)
        dedupe = sha256(f"{entry.kind}\0{entry.source_reference}".encode()).hexdigest()
        doc = entry.model_dump(mode="python")
        doc["student_id"] = owner
        doc["dedupe_key"] = dedupe
        doc["created_at"] = datetime.now(timezone.utc)
        doc["updated_at"] = doc["created_at"]
        try:
            await self.facts.update_one({"student_id": owner, "dedupe_key": dedupe}, {"$setOnInsert": doc}, upsert=True)
        except DuplicateKeyError:
            pass
        saved = await self.facts.find_one({"student_id": owner, "dedupe_key": dedupe})
        return _fact_model(saved)

    async def list_facts(self, student_id: str, *, now: datetime, limit: int = 8) -> list[StudentMemoryEntry]:
        owner = _owner(student_id)
        query = {"student_id": owner, "$or": [{"expires_at": {"$exists": False}}, {"expires_at": None}, {"expires_at": {"$gt": now}}]}
        rows = await self.facts.find(query).sort([("updated_at", DESCENDING), ("_id", ASCENDING)]).limit(limit).to_list(length=limit)
        return [_fact_model(row) for row in rows]

    async def correct_fact(self, student_id: str, memory_id: str, expected_version: int, changes: dict) -> StudentMemoryEntry:
        row = await self.facts.find_one_and_update(
            {"student_id": _owner(student_id), "memory_id": memory_id, "state_version": expected_version},
            {"$set": {**changes, "updated_at": datetime.now(timezone.utc)}, "$inc": {"state_version": 1}},
            return_document=ReturnDocument.AFTER,
        )
        if row is None:
            raise MemoryConflict("stale_or_missing_memory")
        return _fact_model(row)

    async def delete_fact(self, student_id: str, memory_id: str) -> bool:
        result = await self.facts.delete_one({"student_id": _owner(student_id), "memory_id": memory_id})
        return result.deleted_count == 1

    async def prune_facts(self, student_id: str, *, maximum: int):
        owner = _owner(student_id)
        rows = await self.facts.find({"student_id": owner}).sort([("updated_at", DESCENDING)]).skip(maximum).to_list(length=10_000)
        if rows:
            await self.facts.delete_many({"student_id": owner, "memory_id": {"$in": [row["memory_id"] for row in rows]}})

    async def get_conversation(self, student_id: str, scope_hash: str):
        return await self.conversations.find_one({"student_id": _owner(student_id), "scope_hash": scope_hash})

    async def save_conversation(self, student_id: str, scope_hash: str, *, expected_version: int,
                                document: dict, expires_at: datetime, now: datetime):
        owner = _owner(student_id)
        if expected_version == 0:
            doc = {**document, "student_id": owner, "scope_hash": scope_hash, "state_version": 1,
                   "updated_at": now, "expires_at": expires_at}
            try:
                await self.conversations.insert_one(doc)
                return doc
            except DuplicateKeyError:
                current = await self.conversations.find_one({"student_id": owner, "scope_hash": scope_hash})
                if current and current.get("expires_at") and current["expires_at"] <= now:
                    expected_version = current.get("state_version", 0)
                else:
                    raise MemoryConflict("concurrent_agent_memory_update")
        changed = await self.conversations.find_one_and_update(
            {"student_id": owner, "scope_hash": scope_hash, "state_version": expected_version},
            {"$set": {**document, "updated_at": now, "expires_at": expires_at}, "$inc": {"state_version": 1}},
            return_document=ReturnDocument.AFTER,
        )
        if changed is None:
            raise MemoryConflict("stale_agent_memory_update")
        return changed


def _owner(student_id: str) -> ObjectId:
    if not ObjectId.is_valid(student_id):
        raise ValueError("verified student identifier is invalid")
    return ObjectId(student_id)


def _fact_model(row: dict) -> StudentMemoryEntry:
    # Mongo stores the trusted owner as BSON ObjectId; the application contract
    # deliberately exposes a stable string ID. Keep the schema strict and make
    # that representation change explicit at the repository boundary.
    payload = {key: value for key, value in row.items() if key not in {"_id", "dedupe_key"}}
    owner = payload.get("student_id")
    if isinstance(owner, ObjectId):
        payload["student_id"] = str(owner)
    return StudentMemoryEntry.model_validate(payload)
