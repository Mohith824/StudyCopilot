"""Async MongoDB repository for minimal incoming WhatsApp message records."""

import re
import secrets
from datetime import datetime, timedelta, timezone

from pymongo import ASCENDING
from pymongo.errors import DuplicateKeyError
from pymongo import ReturnDocument

from app.schemas.whatsapp import StoredWhatsAppIncomingMessage


class WhatsAppIncomingMessageRepository:
    def __init__(self, database):
        self.collection = database["whatsapp_incoming_messages"]

    async def ensure_indexes(self) -> None:
        await self.collection.create_index(
            [
                ("receiving_phone_number_id", ASCENDING),
                ("whatsapp_message_id", ASCENDING),
            ],
            unique=True,
            name="uq_whatsapp_incoming_receiver_message",
        )
        await self.collection.create_index(
            [
                ("processing_status", ASCENDING),
                ("next_retry_at", ASCENDING),
                ("received_at", ASCENDING),
            ],
            name="ix_whatsapp_incoming_processing",
        )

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
