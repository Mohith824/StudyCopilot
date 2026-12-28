"""Mongo-backed implementation of the bounded, verified agent memory store."""

from datetime import date, datetime, timedelta, timezone
from hashlib import sha256

from app.database.student_memory_repository import StudentMemoryRepository
from app.schemas.ai_agent import AgentConversationMemory


class MongoAgentMemoryStore:
    def __init__(self, repository: StudentMemoryRepository, *, turn_limit: int = 6, ttl_seconds: int = 7_776_000,
                 clock=None):
        if not 1 <= turn_limit <= 12 or ttl_seconds < 1:
            raise ValueError("invalid agent memory bounds")
        self.repository = repository
        self.turn_limit = turn_limit
        self.ttl_seconds = ttl_seconds
        self.clock = clock or (lambda: datetime.now(timezone.utc))

    async def get(self, scope_key: str, *, student_id: str | None) -> AgentConversationMemory:
        now = self.clock().astimezone(timezone.utc)
        if not student_id:
            return AgentConversationMemory(updated_at=now)
        scope_hash = sha256(scope_key.encode("utf-8")).hexdigest()
        row = await self.repository.get_conversation(student_id, scope_hash)
        if row is None or row.get("expires_at") and row["expires_at"] <= now:
            return AgentConversationMemory(student_id=student_id, updated_at=now)
        payload = {key: value for key, value in row.items() if key not in {"_id", "scope_hash", "expires_at"}}
        payload["student_id"] = str(payload["student_id"])
        offer = payload.get("pending_plan_offer")
        if isinstance(offer, dict) and isinstance(offer.get("study_date"), str):
            offer["study_date"] = date.fromisoformat(offer["study_date"])
        return AgentConversationMemory.model_validate(payload)

    async def save(self, scope_key: str, memory: AgentConversationMemory) -> None:
        if not memory.student_id:
            return
        now = self.clock().astimezone(timezone.utc)
        scope_hash = sha256(scope_key.encode("utf-8")).hexdigest()
        bounded = memory.model_copy(deep=True)
        bounded.turns = bounded.turns[-self.turn_limit:]
        document = bounded.model_dump(mode="python", exclude={"student_id", "state_version"})
        if bounded.pending_plan_offer is not None:
            # MongoDB's BSON codec does not support datetime.date. Persist
            # date-only values using the project's ISO date string convention.
            document["pending_plan_offer"]["study_date"] = bounded.pending_plan_offer.study_date.isoformat()
        row = await self.repository.save_conversation(
            memory.student_id, scope_hash, expected_version=memory.state_version, document=document,
            expires_at=now + timedelta(seconds=self.ttl_seconds), now=now,
        )
        memory.state_version = row["state_version"]

