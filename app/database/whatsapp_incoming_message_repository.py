"""Async MongoDB repository for minimal incoming WhatsApp message records."""

import re
import secrets
import hashlib
from datetime import datetime, timedelta, timezone

from pymongo import ASCENDING
from pymongo.errors import DuplicateKeyError
from pymongo import ReturnDocument

from app.schemas.whatsapp import StoredWhatsAppIncomingMessage


class WhatsAppIncomingMessageRepository:
    def __init__(self, database):
        self.database = database
        self.collection = database["whatsapp_incoming_messages"]
        self.scope_locks = None

    async def ensure_indexes(self) -> None:
        await self.collection.create_index(
            [
                ("receiving_phone_number_id", ASCENDING),
                ("whatsapp_message_id", ASCENDING),
            ],
            unique=True,
            name="uq_whatsapp_incoming_receiver_message",
        )
        self.scope_locks = self.database["whatsapp_incoming_processing_locks"]
        await self.scope_locks.create_index([("scope_key", ASCENDING)], unique=True, name="uq_whatsapp_incoming_scope_lock")
        await self.collection.create_index(
            [("processing_status", ASCENDING), ("next_retry_at", ASCENDING), ("received_at", ASCENDING)],
            name="ix_whatsapp_incoming_processing",
        )

    def _scope_lock_collection(self):
        if self.scope_locks is None:
            self.scope_locks = self.database["whatsapp_incoming_processing_locks"]
        return self.scope_locks

    @staticmethod
    def _scope_for_document(document: dict) -> tuple[str, dict]:
        business_id = document.get("business_account_id") or ""
        receiver_id = document.get("receiving_phone_number_id") or ""
        if document.get("identity_conflict"):
            kind, key = "message", document.get("whatsapp_message_id", "")
            selector = {"whatsapp_message_id": key}
        elif document.get("business_scoped_user_id"):
            kind, key = "business_scoped_user_id", document["business_scoped_user_id"]
            selector = {"business_scoped_user_id": key}
        elif document.get("sender_phone_number"):
            from app.services.phone_normalization import normalize_phone

            kind, key = "phone_number", normalize_phone(document["sender_phone_number"])
            selector = {"business_scoped_user_id": None, "sender_phone_number": document["sender_phone_number"]}
        else:
            kind, key = "message", document.get("whatsapp_message_id", "")
            selector = {"whatsapp_message_id": key}
        digest = hashlib.sha256(f"{business_id}|{receiver_id}|{kind}|{key}".encode()).hexdigest()
        return digest, {
            "business_account_id": document.get("business_account_id"),
            "receiving_phone_number_id": receiver_id,
            **selector,
        }

    async def claim_next_sequential(
        self,
        worker_id: str,
        *,
        lease_seconds: int = 60,
        max_attempts: int = 5,
        now: datetime | None = None,
    ) -> dict | None:
        """Lock one sender scope and claim its oldest eligible incoming message."""
        now = now or datetime.now(timezone.utc)
        cursor = self.collection.find(
            {
                "processing_status": "received",
                "$and": [
                    {"$or": [{"attempt_count": {"$lt": max_attempts}}, {"attempt_count": {"$exists": False}}]},
                    {"$or": [{"next_retry_at": {"$exists": False}}, {"next_retry_at": None}, {"next_retry_at": {"$lte": now}}]},
                ],
            }
        ).sort([("received_at", ASCENDING)]).limit(100)
        candidates = await cursor.to_list(length=100)
        if not candidates:
            return None
        scope_locks = self._scope_lock_collection()
        for candidate in candidates:
            scope_key, scope_query = self._scope_for_document(candidate)
            lock_token = secrets.token_urlsafe(24)
            try:
                await scope_locks.find_one_and_update(
                    {
                        "scope_key": scope_key,
                        "$or": [
                            {"lease_expires_at": {"$exists": False}},
                            {"lease_expires_at": {"$lte": now}},
                        ],
                    },
                    {"$set": {"claim_token": lock_token, "worker_id": worker_id, "lease_expires_at": now + timedelta(seconds=lease_seconds)}},
                    upsert=True,
                    return_document=ReturnDocument.AFTER,
                )
            except DuplicateKeyError:
                continue

            claim_token = secrets.token_urlsafe(32)
            claimed = await self.collection.find_one_and_update(
                {
                    **scope_query,
                    "processing_status": "received",
                    "$and": [
                        {"$or": [{"attempt_count": {"$lt": max_attempts}}, {"attempt_count": {"$exists": False}}]},
                        {"$or": [{"next_retry_at": {"$exists": False}}, {"next_retry_at": None}, {"next_retry_at": {"$lte": now}}]},
                    ],
                },
                {
                    "$set": {"processing_status": "processing", "claim_token": claim_token, "worker_id": worker_id, "processing_lease_expires_at": now + timedelta(seconds=lease_seconds)},
                    "$inc": {"attempt_count": 1},
                    "$unset": {"completed_at": "", "error_info": ""},
                },
                sort=[("received_at", ASCENDING)],
                return_document=ReturnDocument.AFTER,
            )
            if claimed is None:
                await self.release_scope(scope_key, lock_token)
                continue
            return {"claimed_message": claimed, "scope_key": scope_key, "scope_lock_token": lock_token}
        return None

    async def release_scope(self, scope_key: str, lock_token: str) -> None:
        await self._scope_lock_collection().delete_one({"scope_key": scope_key, "claim_token": lock_token})

    async def insert_if_new(self, message: StoredWhatsAppIncomingMessage) -> bool:
        """Atomically insert once; return False for an existing message without updating it."""
        document = message.model_dump(mode="python")
        try:
            await self.collection.insert_one(document)
            return True
        except DuplicateKeyError:
            existing = await self.collection.find_one(
                {
                    "receiving_phone_number_id": message.receiving_phone_number_id,
                    "whatsapp_message_id": message.whatsapp_message_id,
                },
                {"_id": 1},
            )
            if existing is None:
                raise
            return False

    async def get_by_message_id(
        self,
        receiving_phone_number_id: str,
        whatsapp_message_id: str,
    ) -> StoredWhatsAppIncomingMessage | None:
        document = await self.collection.find_one(
            {
                "receiving_phone_number_id": receiving_phone_number_id,
                "whatsapp_message_id": whatsapp_message_id,
            }
        )
        return StoredWhatsAppIncomingMessage.model_validate(document) if document else None

    async def claim_next(
        self,
        worker_id: str,
        *,
        lease_seconds: int = 60,
        max_attempts: int = 5,
        now: datetime | None = None,
    ) -> dict | None:
        """Atomically claim one due message using a fresh per-claim token."""
        now = now or datetime.now(timezone.utc)
        claim_token = secrets.token_urlsafe(32)
        return await self.collection.find_one_and_update(
            {
                "processing_status": "received",
                "$and": [
                    {
                        "$or": [
                            {"attempt_count": {"$lt": max_attempts}},
                            {"attempt_count": {"$exists": False}},
                        ]
                    },
                    {
                        "$or": [
                            {"next_retry_at": {"$exists": False}},
                            {"next_retry_at": None},
                            {"next_retry_at": {"$lte": now}},
                        ]
                    },
                ],
            },
            {
                "$set": {
                    "processing_status": "processing",
                    "claim_token": claim_token,
                    "worker_id": worker_id,
                    "processing_lease_expires_at": now + timedelta(seconds=lease_seconds),
                },
                "$inc": {"attempt_count": 1},
                "$unset": {"completed_at": "", "error_info": ""},
            },
            sort=[("received_at", ASCENDING)],
            return_document=ReturnDocument.AFTER,
        )

    async def mark_completed(
        self,
        receiving_phone_number_id: str,
        whatsapp_message_id: str,
        claim_token: str,
        *,
        identification_status: str = "not_attempted",
        matched_student_id: str | None = None,
        identity_linkage_status: str = "unverified",
        routing_status: str = "not_attempted",
        routing_outgoing_message_id: str | None = None,
        routing_sanitized_reason: str | None = None,
        now: datetime | None = None,
    ) -> bool:
        now = now or datetime.now(timezone.utc)
        result = await self.collection.update_one(
            {
                "receiving_phone_number_id": receiving_phone_number_id,
                "whatsapp_message_id": whatsapp_message_id,
                "processing_status": "processing",
                "claim_token": claim_token,
                "processing_lease_expires_at": {"$gt": now},
            },
            {
                "$set": {
                    "processing_status": "completed",
                    "completed_at": now,
                    "identification_status": identification_status,
                    "matched_student_id": matched_student_id,
                    "identity_linkage_status": identity_linkage_status,
                    "routing_status": routing_status,
                    "routing_outgoing_message_id": routing_outgoing_message_id,
                    "routing_sanitized_reason": routing_sanitized_reason,
                },
                "$unset": {
                    "claim_token": "",
                    "worker_id": "",
                    "processing_lease_expires_at": "",
                    "next_retry_at": "",
                    "error_info": "",
                },
            },
        )
        return result.modified_count == 1

    async def record_failure(
        self,
        receiving_phone_number_id: str,
        whatsapp_message_id: str,
        claim_token: str,
        error_code: str,
        *,
        max_attempts: int = 5,
        base_retry_seconds: int = 2,
        max_retry_seconds: int = 300,
        now: datetime | None = None,
    ) -> bool:
        """Record a safe error code and schedule bounded exponential retry."""
        now = now or datetime.now(timezone.utc)
        safe_error_code = error_code if re.fullmatch(r"[a-z0-9_]{1,64}", error_code) else "processing_error"
        key = {
            "receiving_phone_number_id": receiving_phone_number_id,
            "whatsapp_message_id": whatsapp_message_id,
            "processing_status": "processing",
            "claim_token": claim_token,
            "processing_lease_expires_at": {"$gt": now},
        }
        claimed = await self.collection.find_one(key, {"attempt_count": 1})
        if claimed is None:
            return False

        attempts = int(claimed.get("attempt_count", 1))
        terminal = attempts >= max_attempts
        update: dict = {
            "$set": {
                "processing_status": "failed" if terminal else "received",
                "error_info": safe_error_code,
            },
            "$unset": {
                "claim_token": "",
                "worker_id": "",
                "processing_lease_expires_at": "",
            },
        }
        if terminal:
            update["$unset"]["next_retry_at"] = ""
        else:
            delay = min(base_retry_seconds * (2 ** max(0, attempts - 1)), max_retry_seconds)
            update["$set"]["next_retry_at"] = now + timedelta(seconds=delay)

        result = await self.collection.update_one(key, update)
        return result.modified_count == 1

    async def recover_expired_leases(
        self,
        *,
        max_attempts: int = 5,
        now: datetime | None = None,
    ) -> int:
        """Make expired claims eligible again or terminalize exhausted messages."""
        now = now or datetime.now(timezone.utc)
        expired = {
            "processing_status": "processing",
            "processing_lease_expires_at": {"$lte": now},
        }
        exhausted = await self.collection.update_many(
            {**expired, "attempt_count": {"$gte": max_attempts}},
            {
                "$set": {"processing_status": "failed", "error_info": "processing_lease_expired"},
                "$unset": {
                    "claim_token": "",
                    "worker_id": "",
                    "processing_lease_expires_at": "",
                    "next_retry_at": "",
                },
            },
        )
        retryable = await self.collection.update_many(
            {**expired, "attempt_count": {"$lt": max_attempts}},
            {
                "$set": {
                    "processing_status": "received",
                    "next_retry_at": now,
                    "error_info": "processing_lease_expired",
                },
                "$unset": {
                    "claim_token": "",
                    "worker_id": "",
                    "processing_lease_expires_at": "",
                },
            },
        )
        return exhausted.modified_count + retryable.modified_count
