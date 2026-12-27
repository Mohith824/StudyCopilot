"""Owner-scoped reminders and durable scheduler job claims."""

from datetime import datetime, time, timedelta, timezone
import secrets

from bson import ObjectId
from pymongo import ASCENDING, ReturnDocument
from pymongo.errors import DuplicateKeyError


class ReminderRepository:
    def __init__(self, database):
        self.collection = database["student_reminders"]
        self.preferences = database["student_reminder_preferences"]

    async def ensure_indexes(self):
        await self.collection.create_index([("student_id", ASCENDING), ("event_key", ASCENDING)], unique=True,
                                           name="uq_reminder_owner_event")
        await self.collection.create_index([("student_id", ASCENDING), ("status", ASCENDING), ("remind_at", ASCENDING)],
                                           name="ix_reminder_owner_due")
        await self.collection.create_index([("status", ASCENDING), ("remind_at", ASCENDING)], name="ix_reminder_due")
        await self.preferences.create_index([("student_id", ASCENDING)], unique=True, name="uq_reminder_preferences_owner")

    async def upsert(self, document: dict) -> tuple[dict, bool]:
        query = {"student_id": document["student_id"], "event_key": document["event_key"]}
        existing = await self.collection.find_one(query)
        if existing:
            if existing.get("status") == "scheduled":
                updated = await self.collection.find_one_and_update(
                    {**query, "status": "scheduled"},
                    {"$set": {k: v for k, v in document.items() if k not in {"reminder_id", "created_at", "event_key", "student_id"}}},
                    return_document=ReturnDocument.AFTER,
                )
                return updated or existing, False
            return existing, False
        try:
            await self.collection.insert_one(document)
            return document, True
        except DuplicateKeyError:
            existing = await self.collection.find_one(query)
            if existing is None:
                raise
            return existing, False

    async def get(self, student_id: str, reminder_id: str):
        if not ObjectId.is_valid(student_id):
            return None
        return await self.collection.find_one({"student_id": ObjectId(student_id), "reminder_id": reminder_id})

    async def list_for_student(self, student_id: str, status: str = "upcoming", limit: int = 100):
        if not ObjectId.is_valid(student_id):
            return []
        query = {"student_id": ObjectId(student_id)}
        if status == "upcoming":
            query["status"] = {"$in": ["scheduled", "queued"]}
        elif status == "completed":
            query["status"] = {"$in": ["accepted", "delivered"]}
        elif status == "all":
            pass
        else:
            raise ValueError("unsupported reminder status filter")
        return await self.collection.find(query).sort("remind_at", ASCENDING).limit(limit).to_list(length=limit)

    async def cancel_obsolete_generated(self, student_id: str, current_event_keys: set[str], *, now: datetime):
        if not ObjectId.is_valid(student_id):
            return 0
        result = await self.collection.update_many(
            {"student_id": ObjectId(student_id), "reminder_type": {"$ne": "custom"},
             "status": {"$in": ["scheduled", "suppressed"]}, "event_key": {"$nin": list(current_event_keys)}},
            {"$set": {"status": "cancelled", "suppression_reason": "source_record_changed_or_removed", "updated_at": now}},
        )
        return result.modified_count

    async def reactivate_preference_suppressed(self, student_id: str, *, now: datetime):
        """Explicit opt-in may re-enable reminders previously suppressed for opt-out."""
        if not ObjectId.is_valid(student_id):
            return []
        query = {"student_id": ObjectId(student_id), "status": "suppressed",
                 "suppression_reason": "reminders_not_enabled"}
        candidates = await self.collection.find(query).to_list(length=1000)
        if not candidates:
            return []
        await self.collection.update_many(
            query,
            {"$set": {"status": "scheduled", "suppression_reason": None, "updated_at": now}},
        )
        candidate_ids = [row["reminder_id"] for row in candidates]
        return await self.collection.find({"student_id": ObjectId(student_id), "reminder_id": {"$in": candidate_ids},
                                           "status": "scheduled"}).to_list(length=1000)

    async def set_status(self, reminder_id: str, status: str, suppression_reason: str | None):
        return await self.collection.update_one(
            {"reminder_id": reminder_id, "status": {"$in": ["scheduled", "queued", "suppressed"]}},
            {"$set": {"status": status, "suppression_reason": suppression_reason, "updated_at": datetime.now(timezone.utc)}},
        )

    async def update_custom(self, student_id: str, reminder_id: str, *, changes: dict, operation_id: str):
        if not ObjectId.is_valid(student_id):
            return None
        return await self.collection.find_one_and_update(
            {"student_id": ObjectId(student_id), "reminder_id": reminder_id,
             "reminder_type": "custom", "status": {"$in": ["scheduled", "suppressed"]},
             "applied_operation_ids": {"$ne": operation_id}},
            {"$set": {**changes, "updated_at": datetime.now(timezone.utc)},
             "$addToSet": {"applied_operation_ids": operation_id}},
            return_document=ReturnDocument.AFTER,
        )

    async def cancel(self, student_id: str, reminder_id: str, operation_id: str):
        return await self.update_custom(student_id, reminder_id, changes={"status": "cancelled"}, operation_id=operation_id)

    async def get_preferences(self, student_id: str):
        if not ObjectId.is_valid(student_id):
            return None
        return await self.preferences.find_one({"student_id": ObjectId(student_id)})

    async def set_preferences(self, student_id: str, values: dict):
        if not ObjectId.is_valid(student_id):
            raise ValueError("invalid student owner")
        # BSON has no time-only type. Persist local clock preferences as ISO text
        # and let the validated preference schemas parse them back to `time`.
        values = {key: value.isoformat() if isinstance(value, time) else value for key, value in values.items()}
        values = {**values, "updated_at": datetime.now(timezone.utc)}
        return await self.preferences.find_one_and_update(
            {"student_id": ObjectId(student_id)}, {"$set": values, "$setOnInsert": {"student_id": ObjectId(student_id)}},
            upsert=True, return_document=ReturnDocument.AFTER,
        )


class SchedulerJobRepository:
    def __init__(self, database):
        self.collection = database["scheduler_jobs"]

    async def ensure_indexes(self):
        await self.collection.create_index([("job_key", ASCENDING)], unique=True, name="uq_scheduler_job_key")
        await self.collection.create_index([("status", ASCENDING), ("due_at", ASCENDING), ("next_attempt_at", ASCENDING)],
                                           name="ix_scheduler_due_jobs")
        await self.collection.create_index([("status", ASCENDING), ("lease_expires_at", ASCENDING)], name="ix_scheduler_expired_lease")

    async def upsert_reminder(self, *, job_id: str, job_key: str, reminder_id: str, student_id: str,
                              due_at: datetime, now: datetime, allow_reactivate: bool = False):
        result = await self.collection.update_one(
            {"job_key": job_key},
            {"$setOnInsert": {"job_id": job_id, "job_key": job_key, "reminder_id": reminder_id,
                              "student_id": ObjectId(student_id), "due_at": due_at, "status": "pending",
                              "attempt_count": 0, "created_at": now, "updated_at": now}},
            upsert=True,
        )
        if allow_reactivate:
            await self.collection.update_one(
                {"job_key": job_key, "status": {"$in": ["completed", "failed", "expired"]}},
                {"$set": {"status": "pending", "attempt_count": 0, "due_at": due_at,
                          "next_attempt_at": None, "sanitized_error_code": None, "updated_at": now}},
            )
        return result

    async def upsert_summary(self, *, job_id: str, job_key: str, student_id: str,
                             summary_type: str, period_start: str, due_at: datetime, now: datetime):
        if summary_type not in {"daily_briefing", "weekly_summary"}:
            raise ValueError("unsupported academic summary job type")
        pending = await self.collection.update_one(
            {"job_key": job_key, "status": "pending"},
            {"$set": {"due_at": due_at, "updated_at": now}},
        )
        if pending.matched_count:
            return pending
        try:
            return await self.collection.update_one(
                {"job_key": job_key},
                {"$setOnInsert": {"job_id": job_id, "job_key": job_key, "job_type": summary_type,
                                  "summary_type": summary_type, "period_start": period_start,
                                  "student_id": ObjectId(student_id), "due_at": due_at, "status": "pending",
                                  "attempt_count": 0, "created_at": now, "updated_at": now}},
                upsert=True,
            )
        except DuplicateKeyError:
            # Concurrent scheduler reconciliation may race on the unique key.
            # The winning row is the one durable job for this owner/period.
            existing = await self.collection.find_one({"job_key": job_key})
            if existing is None:
                raise
            return existing

    async def cancel_summary_jobs(self, student_id: str, summary_type: str, *, keep_period_start: str | None, now: datetime):
        if not ObjectId.is_valid(student_id):
            return 0
        query = {"student_id": ObjectId(student_id), "job_type": summary_type, "status": "pending"}
        query["period_start"] = {"$ne": keep_period_start} if keep_period_start else {"$exists": True}
        expired = await self.collection.update_many(
            {**query, "due_at": {"$lte": now}},
            {"$set": {"status": "expired", "sanitized_error_code": "summary_catchup_expired", "updated_at": now}},
        )
        replaced = await self.collection.update_many(
            {**query, "due_at": {"$gt": now}},
            {"$set": {"status": "completed", "sanitized_error_code": "summary_schedule_replaced", "updated_at": now}},
        )
        return expired.modified_count + replaced.modified_count

    async def claim_next(self, worker_id: str, *, lease_seconds: int, max_attempts: int, now: datetime):
        return await self.collection.find_one_and_update(
            {"status": "pending", "attempt_count": {"$lt": max_attempts}, "due_at": {"$lte": now},
             "$or": [{"next_attempt_at": {"$exists": False}}, {"next_attempt_at": None}, {"next_attempt_at": {"$lte": now}}]},
            {"$set": {"status": "processing", "worker_id": worker_id, "claim_token": secrets.token_urlsafe(32),
                      "lease_expires_at": now + timedelta(seconds=lease_seconds), "updated_at": now},
             "$inc": {"attempt_count": 1}}, sort=[("due_at", ASCENDING)], return_document=ReturnDocument.AFTER,
        )

    async def complete(self, job_id: str, token: str, *, now: datetime):
        return await self.collection.update_one(
            {"job_id": job_id, "status": "processing", "claim_token": token, "lease_expires_at": {"$gt": now}},
            {"$set": {"status": "completed", "updated_at": now}, "$unset": {"claim_token": "", "worker_id": "", "lease_expires_at": ""}},
        )

    async def fail(self, job_id: str, token: str, *, now: datetime, error_code: str, delay_seconds: int | None, max_attempts: int):
        base = {"job_id": job_id, "status": "processing", "claim_token": token,
                "lease_expires_at": {"$gt": now}}
        if delay_seconds is not None:
            retry = await self.collection.update_one(
                {**base, "attempt_count": {"$lt": max_attempts}},
                {"$set": {"status": "pending", "updated_at": now, "sanitized_error_code": error_code,
                          "next_attempt_at": now + timedelta(seconds=max(1, delay_seconds))},
                 "$unset": {"claim_token": "", "worker_id": "", "lease_expires_at": ""}},
            )
            if retry.modified_count:
                return retry
        return await self.collection.update_one(
            {**base, "attempt_count": {"$gte": max_attempts}} if delay_seconds is not None else base,
            {"$set": {"status": "failed", "updated_at": now, "sanitized_error_code": error_code},
             "$unset": {"claim_token": "", "worker_id": "", "lease_expires_at": "", "next_attempt_at": ""}},
        )

    async def recover_expired(self, *, now: datetime, max_attempts: int):
        failed = await self.collection.update_many(
            {"status": "processing", "lease_expires_at": {"$lte": now}, "attempt_count": {"$gte": max_attempts}},
            {"$set": {"status": "failed", "sanitized_error_code": "lease_expired_attempts_exhausted", "updated_at": now},
             "$unset": {"claim_token": "", "worker_id": "", "lease_expires_at": ""}},
        )
        due = await self.collection.update_many(
            {"status": "processing", "lease_expires_at": {"$lte": now}, "attempt_count": {"$lt": max_attempts}},
            {"$set": {"status": "pending", "next_attempt_at": now, "sanitized_error_code": "lease_expired", "updated_at": now},
             "$unset": {"claim_token": "", "worker_id": "", "lease_expires_at": ""}},
        )
        return failed.modified_count + due.modified_count
