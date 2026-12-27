"""Authorized operations for minimal structured student memory."""

from datetime import datetime, timedelta, timezone
from uuid import uuid4

from app.schemas.student_memory import StudentMemoryCorrection, StudentMemoryCreate, StudentMemoryEntry


class StudentMemoryService:
    def __init__(self, repository, *, retention_days: int = 90, maximum_entries: int = 100,
                 context_limit: int = 8, clock=None):
        if retention_days < 1 or maximum_entries < 1 or context_limit < 1:
            raise ValueError("memory limits must be positive")
        self.repository = repository
        self.retention_days = retention_days
        self.maximum_entries = maximum_entries
        self.context_limit = context_limit
        self.clock = clock or (lambda: datetime.now(timezone.utc))

    async def remember(self, student_id: str, value: StudentMemoryCreate) -> StudentMemoryEntry:
        now = self.clock().astimezone(timezone.utc)
        expires = value.expires_at or now + timedelta(days=self.retention_days)
        if expires.tzinfo is None or expires.utcoffset() is None:
            raise ValueError("memory expiration must be timezone-aware")
        if expires <= now:
            raise ValueError("memory expiration must be in the future")
        entry = StudentMemoryEntry(
            memory_id=str(uuid4()), student_id=student_id, kind=value.kind, value=value.value,
            subject=value.subject, duration_minutes=value.duration_minutes, provenance=value.provenance,
            source_reference=value.source_reference, confidence=value.confidence, created_at=now,
            updated_at=now, expires_at=expires,
        )
        saved = await self.repository.create_fact(student_id, entry)
        await self.repository.prune_facts(student_id, maximum=self.maximum_entries)
        return saved

    async def retrieve(self, student_id: str, *, query: str = "", limit: int | None = None) -> list[StudentMemoryEntry]:
        cap = min(limit or self.context_limit, self.context_limit)
        now = self.clock().astimezone(timezone.utc)
        entries = await self.repository.list_facts(student_id, now=now, limit=self.maximum_entries)
        words = {word.casefold().strip(".,!?;:") for word in query.split() if len(word) > 2}
        # Relevance matches are ordered first, then by recency; ties are deterministic.
        def rank(entry):
            terms = {entry.kind.replace("_", " ").casefold(), (entry.subject or "").casefold(), entry.value.casefold()}
            matched = sum(1 for word in words if any(word in term for term in terms))
            return (-matched, -entry.updated_at.timestamp(), entry.memory_id)
        return sorted(entries, key=rank)[:cap]

    async def correct(self, student_id: str, memory_id: str, *, expected_version: int,
                      changes: dict) -> StudentMemoryEntry:
        allowed = {"value", "subject", "duration_minutes", "expires_at"}
        if not changes or not set(changes) <= allowed:
            raise ValueError("memory correction fields are invalid")
        validated = StudentMemoryCorrection.model_validate(changes)
        clean = validated.model_dump(exclude_unset=True)
        if clean.get("expires_at") is not None and clean["expires_at"] <= self.clock().astimezone(timezone.utc):
            raise ValueError("memory expiration must be in the future")
        return await self.repository.correct_fact(student_id, memory_id, expected_version, clean)

    async def delete(self, student_id: str, memory_id: str) -> bool:
        return await self.repository.delete_fact(student_id, memory_id)
