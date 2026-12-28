"""Durable outgoing-message queue, recipient preferences, and delivery events."""

import hashlib
from datetime import datetime, timedelta, timezone

from pymongo import ASCENDING, ReturnDocument
from pymongo.errors import DuplicateKeyError

from app.schemas.whatsapp_outgoing_message import WhatsAppOutgoingMessage


def _sanitized_provider_diagnostics(
    http_status: int | None, meta_error_code: int | None, meta_error_subcode: int | None,
) -> dict[str, int]:
    values: dict[str, int] = {}
    if isinstance(http_status, int) and not isinstance(http_status, bool) and 100 <= http_status <= 599:
        values["sanitized_http_status"] = http_status
    for key, value in (("sanitized_meta_error_code", meta_error_code),
                       ("sanitized_meta_error_subcode", meta_error_subcode)):
        if isinstance(value, int) and not isinstance(value, bool) and -(2**31) <= value <= 2**31 - 1:
            values[key] = value
    return values

DELIVERY_RANK = {"failed": 0, "sent": 1, "delivered": 2, "read": 3}


class WhatsAppOutgoingMessageRepository:
    def __init__(self, database):
        self.collection = database["whatsapp_outgoing_messages"]
        self.status_events = database["whatsapp_delivery_status_events"]
        self.reminders = database["student_reminders"]
        self.summaries = database["academic_summaries"]

    async def ensure_indexes(self) -> None:
        # Existing reply rows retain their legacy unique key. New scheduled rows
        # carry no incoming message ID, so the legacy key must be partial.
        if hasattr(self.collection, "index_information"):
            indexes = await self.collection.index_information()
            info = indexes.get("uq_outgoing_reply_per_scoped_incoming_message")
            if info and not info.get("partialFilterExpression"):
                await self.collection.drop_index("uq_outgoing_reply_per_scoped_incoming_message")
        await self.collection.create_index(
            [
                ("business_account_id", ASCENDING),
                ("receiving_phone_number_id", ASCENDING),
                ("source_incoming_message_id", ASCENDING),
            ],
            unique=True,
            partialFilterExpression={"source_incoming_message_id": {"$type": "string"}},
            name="uq_outgoing_reply_per_scoped_incoming_message",
        )
        await self.collection.create_index(
            [("business_account_id", ASCENDING), ("receiving_phone_number_id", ASCENDING),
             ("source_type", ASCENDING), ("source_event_id", ASCENDING)],
            unique=True,
            partialFilterExpression={"source_type": "scheduled_notification", "source_event_id": {"$type": "string"}},
            name="uq_scheduled_outgoing_per_event",
        )
        await self.collection.create_index(
            [("processing_status", ASCENDING), ("next_retry_at", ASCENDING), ("created_at", ASCENDING)],
            name="ix_whatsapp_outgoing_queue",
        )
        await self.collection.create_index(
            [("business_account_id", ASCENDING), ("receiving_phone_number_id", ASCENDING), ("meta_message_id", ASCENDING)],
            name="ix_whatsapp_outgoing_meta_correlation",
        )
        await self.status_events.create_index(
            [("event_key", ASCENDING)], unique=True, name="uq_whatsapp_delivery_status_event"
        )
        await self.status_events.create_index(
            [
                ("business_account_id", ASCENDING),
                ("receiving_phone_number_id", ASCENDING),
                ("meta_message_id", ASCENDING),
            ],
            name="ix_whatsapp_delivery_status_correlation",
        )
        await self.status_events.create_index(
            [("correlated_at", ASCENDING), ("received_at", ASCENDING)],
            name="ix_whatsapp_delivery_status_pending_correlation",
        )

    async def create_pending(self, message: WhatsAppOutgoingMessage) -> tuple[WhatsAppOutgoingMessage, bool]:
        query = {
            "business_account_id": message.business_account_id,
            "receiving_phone_number_id": message.receiving_phone_number_id,
        }
        if message.source_type == "scheduled_notification":
            query.update({"source_type": message.source_type, "source_event_id": message.source_event_id})
        else:
            query["source_incoming_message_id"] = message.source_incoming_message_id
        try:
            await self.collection.insert_one(message.model_dump(mode="python"))
            return message, True
        except DuplicateKeyError:
            existing = await self.collection.find_one(query)
            if existing is None:
                raise
            return WhatsAppOutgoingMessage.model_validate(existing), False

    async def queue_scheduled_notification(self, reminder, student, template_name: str,
                                           language_code: str, business_account_id: str,
                                           receiving_phone_number_id: str) -> bool:
        from app.services.phone_normalization import normalize_phone

        destination = normalize_phone(student["phone_number"])
        message = WhatsAppOutgoingMessage(
            source_incoming_message_id=None, source_type="scheduled_notification",
            source_event_id=reminder["event_key"], scheduled_reminder_id=reminder["reminder_id"],
            business_account_id=business_account_id, receiving_phone_number_id=receiving_phone_number_id,
            recipient_identity_kind="phone_number", recipient_identity_key=destination,
            normalized_destination=destination, requires_verified_identity=True,
            expected_student_id=str(reminder["student_id"]), message_type="template",
            template_name=template_name, template_language_code=language_code,
            template_components=[{"type": "body", "parameters": [{"type": "text", "text": reminder["title"]}]}],
            reply_content="Approved reminder template notification.", synthetic_source=False,
        )
        _saved, created = await self.create_pending(message)
        return created

    async def queue_scheduled_summary(self, summary, student, template_name: str, language_code: str,
                                      business_account_id: str, receiving_phone_number_id: str) -> bool:
        from app.services.phone_normalization import normalize_phone

        destination = normalize_phone(student["phone_number"])
        message = WhatsAppOutgoingMessage(
            source_incoming_message_id=None, source_type="scheduled_notification",
            source_event_id=summary.summary_id, scheduled_summary_id=summary.summary_id,
            business_account_id=business_account_id, receiving_phone_number_id=receiving_phone_number_id,
            recipient_identity_kind="phone_number", recipient_identity_key=destination,
            normalized_destination=destination, requires_verified_identity=True,
            expected_student_id=summary.student_id, message_type="template",
            template_name=template_name, template_language_code=language_code,
            template_components=[{"type": "body", "parameters": [{"type": "text", "text": summary.content[:900]}]}],
            reply_content="Approved academic summary template notification.", synthetic_source=False,
        )
        _saved, created = await self.create_pending(message)
        return created

    async def find_by_source(self, business_account_id: str, receiving_phone_number_id: str, source_message_id: str):
        document = await self.collection.find_one({
            "business_account_id": business_account_id,
            "receiving_phone_number_id": receiving_phone_number_id,
            "source_incoming_message_id": source_message_id,
        })
        return WhatsAppOutgoingMessage.model_validate(document) if document else None

    async def find_by_id(self, outgoing_message_id: str):
        document = await self.collection.find_one({"outgoing_message_id": outgoing_message_id})
        return WhatsAppOutgoingMessage.model_validate(document) if document else None

    async def find_by_meta_message_id(self, business_account_id: str, receiving_phone_number_id: str, meta_message_id: str):
        document = await self.collection.find_one({
            "business_account_id": business_account_id,
            "receiving_phone_number_id": receiving_phone_number_id,
            "meta_message_id": meta_message_id,
        })
        return WhatsAppOutgoingMessage.model_validate(document) if document else None

    async def claim_next(self, worker_id: str, *, lease_seconds: int, max_attempts: int = 5, now: datetime | None = None):
        now = now or datetime.now(timezone.utc)
        import secrets

        return await self.collection.find_one_and_update(
            {
                "processing_status": "pending",
                "attempt_count": {"$lt": max_attempts},
                "$or": [
                    {"next_retry_at": {"$exists": False}},
                    {"next_retry_at": None},
                    {"next_retry_at": {"$lte": now}},
                ],
            },
            {
                "$set": {
                    "processing_status": "processing",
                    "claim_token": secrets.token_urlsafe(32),
                    "worker_id": worker_id,
                    "lease_expires_at": now + timedelta(seconds=lease_seconds),
                    "dispatched_at": now,
                    "updated_at": now,
                },
                "$inc": {"attempt_count": 1},
            },
            sort=[("created_at", ASCENDING)],
            return_document=ReturnDocument.AFTER,
        )

    async def claim_fresh_pending_by_id(
        self, outgoing_message_id: str, worker_id: str, *, lease_seconds: int,
        now: datetime | None = None,
    ):
        """Atomically claim exactly one pending record that has never been attempted."""
        now = now or datetime.now(timezone.utc)
        import secrets

        return await self.collection.find_one_and_update(
            {
                "outgoing_message_id": outgoing_message_id,
                "processing_status": "pending",
                "attempt_count": 0,
                "$and": [
                    {"$or": [{"claim_token": {"$exists": False}}, {"claim_token": None}]},
                    {"$or": [{"dispatched_at": {"$exists": False}}, {"dispatched_at": None}]},
                    {"$or": [
                        {"next_retry_at": {"$exists": False}},
                        {"next_retry_at": None},
                        {"next_retry_at": {"$lte": now}},
                    ]},
                ],
            },
            {
                "$set": {
                    "processing_status": "processing",
                    "claim_token": secrets.token_urlsafe(32),
                    "worker_id": worker_id,
                    "lease_expires_at": now + timedelta(seconds=lease_seconds),
                    "dispatched_at": now,
                    "updated_at": now,
                },
                "$inc": {"attempt_count": 1},
            },
            return_document=ReturnDocument.AFTER,
        )

    async def mark_accepted(
        self,
        outgoing_message_id: str,
        claim_token: str,
        meta_message_id: str,
        *,
        now: datetime | None = None,
    ) -> bool:
        now = now or datetime.now(timezone.utc)
        result = await self.collection.update_one(
            {
                "outgoing_message_id": outgoing_message_id,
                "processing_status": "processing",
                "claim_token": claim_token,
                "lease_expires_at": {"$gt": now},
            },
            {
                "$set": {
                    "processing_status": "accepted",
                    "meta_message_id": meta_message_id,
                    "accepted_at": now,
                    "updated_at": now,
                },
                "$unset": {"claim_token": "", "worker_id": "", "lease_expires_at": "", "next_retry_at": ""},
            },
        )
        if result.modified_count == 1:
            saved = await self.collection.find_one({"outgoing_message_id": outgoing_message_id})
            await self._apply_pending_status_events(
                outgoing_message_id=outgoing_message_id,
                business_account_id=saved["business_account_id"],
                receiving_phone_number_id=saved["receiving_phone_number_id"],
                meta_message_id=meta_message_id,
                now=now,
            )
            await self.collection.update_one(
                {"outgoing_message_id": outgoing_message_id, "processing_status": "accepted"},
                {"$set": {"status_reconciled_at": now}},
            )
            return True
        return False

    async def mark_retry(
        self, outgoing_message_id: str, claim_token: str, *, delay_seconds: int, error_code: str,
        now: datetime | None = None, http_status: int | None = None,
        meta_error_code: int | None = None, meta_error_subcode: int | None = None,
    ) -> bool:
        now = now or datetime.now(timezone.utc)
        diagnostics = _sanitized_provider_diagnostics(http_status, meta_error_code, meta_error_subcode)
        result = await self.collection.update_one(
            {"outgoing_message_id": outgoing_message_id, "processing_status": "processing", "claim_token": claim_token, "lease_expires_at": {"$gt": now}},
            {
                "$set": {"processing_status": "pending", "next_retry_at": now + timedelta(seconds=delay_seconds), "sanitized_error_code": error_code, "updated_at": now, **diagnostics},
                "$unset": {"claim_token": "", "worker_id": "", "lease_expires_at": "", "dispatched_at": ""},
            },
        )
        return result.modified_count == 1

    async def mark_terminal(
        self, outgoing_message_id: str, claim_token: str, status: str, error_code: str, *,
        now: datetime | None = None, http_status: int | None = None,
        meta_error_code: int | None = None, meta_error_subcode: int | None = None,
    ) -> bool:
        if status not in {"failed", "delivery_uncertain", "suppressed"}:
            raise ValueError("unsupported terminal outgoing status")
        now = now or datetime.now(timezone.utc)
        diagnostics = _sanitized_provider_diagnostics(http_status, meta_error_code, meta_error_subcode)
        result = await self.collection.update_one(
            {"outgoing_message_id": outgoing_message_id, "processing_status": "processing", "claim_token": claim_token, "lease_expires_at": {"$gt": now}},
            {
                "$set": {"processing_status": status, "sanitized_error_code": error_code, "updated_at": now, **diagnostics},
                "$unset": {"claim_token": "", "worker_id": "", "lease_expires_at": "", "next_retry_at": ""},
            },
        )
        return result.modified_count == 1

    async def suppress_pending(self, outgoing_message_id: str, error_code: str, *, now: datetime | None = None) -> bool:
        now = now or datetime.now(timezone.utc)
        result = await self.collection.update_one(
            {"outgoing_message_id": outgoing_message_id, "processing_status": "pending"},
            {"$set": {"processing_status": "suppressed", "sanitized_error_code": error_code, "updated_at": now}},
        )
        return result.modified_count == 1

    async def recover_expired_leases(self, *, now: datetime | None = None) -> int:
        now = now or datetime.now(timezone.utc)
        result = await self.collection.update_many(
            {"processing_status": "processing", "lease_expires_at": {"$lte": now}},
            {
                "$set": {"processing_status": "delivery_uncertain", "sanitized_error_code": "dispatch_lease_expired", "updated_at": now},
                "$unset": {"claim_token": "", "worker_id": "", "lease_expires_at": "", "next_retry_at": ""},
            },
        )
        return result.modified_count

    async def record_delivery_status(
        self,
        *,
        business_account_id: str,
        receiving_phone_number_id: str,
        meta_message_id: str,
        status: str,
        status_at: datetime,
        recipient_phone_number: str | None = None,
        now: datetime | None = None,
    ) -> bool:
        if status not in DELIVERY_RANK:
            return False
        event_identity = "|".join((business_account_id, receiving_phone_number_id, meta_message_id, status, status_at.isoformat(), recipient_phone_number or ""))
        event_key = hashlib.sha256(event_identity.encode()).hexdigest()
        event = {
            "event_key": event_key,
            "business_account_id": business_account_id,
            "receiving_phone_number_id": receiving_phone_number_id,
            "meta_message_id": meta_message_id,
            "status": status,
            "status_at": status_at,
            "recipient_phone_number": recipient_phone_number,
            "received_at": now or datetime.now(timezone.utc),
        }
        try:
            await self.status_events.insert_one(event)
        except DuplicateKeyError:
            pass
        outgoing = await self.find_by_meta_message_id(business_account_id, receiving_phone_number_id, meta_message_id)
        if outgoing is None:
            return False
        await self._apply_status(outgoing.outgoing_message_id, status, status_at)
        await self.status_events.update_one(
            {"event_key": event_key},
            {"$set": {"correlated_at": now or datetime.now(timezone.utc)}},
        )
        return True

    async def reconcile_pending_delivery_status_events(self, *, limit: int = 100) -> int:
        """Repair the crash window between acceptance persistence and status application."""
        cursor = self.collection.find(
            {
                "processing_status": "accepted",
                "meta_message_id": {"$exists": True},
                "status_reconciled_at": {"$exists": False},
            }
        ).sort([("accepted_at", ASCENDING)]).limit(limit)
        outgoing_messages = await cursor.to_list(length=limit)
        reconciled = 0
        for outgoing in outgoing_messages:
            cursor = self.status_events.find(
                {
                    "business_account_id": outgoing["business_account_id"],
                    "receiving_phone_number_id": outgoing["receiving_phone_number_id"],
                    "meta_message_id": outgoing["meta_message_id"],
                }
            )
            events = await cursor.to_list(length=100)
            for event in sorted(events, key=lambda item: (item["status_at"], DELIVERY_RANK[item["status"]])):
                await self._apply_status(outgoing["outgoing_message_id"], event["status"], event["status_at"])
            await self.collection.update_one(
                {"outgoing_message_id": outgoing["outgoing_message_id"], "status_reconciled_at": {"$exists": False}},
                {"$set": {"status_reconciled_at": datetime.now(timezone.utc)}},
            )
            reconciled += 1
        return reconciled

    async def _apply_pending_status_events(self, *, outgoing_message_id, business_account_id, receiving_phone_number_id, meta_message_id, now):
        cursor = self.status_events.find({
            "business_account_id": business_account_id,
            "receiving_phone_number_id": receiving_phone_number_id,
            "meta_message_id": meta_message_id,
        })
        events = await cursor.to_list(length=100)
        for event in sorted(events, key=lambda item: DELIVERY_RANK[item["status"]]):
            await self._apply_status(outgoing_message_id, event["status"], event["status_at"])
            await self.status_events.update_one(
                {"event_key": event["event_key"], "correlated_at": {"$exists": False}},
                {"$set": {"correlated_at": now}},
            )

    async def _apply_status(self, outgoing_message_id: str, status: str, status_at: datetime) -> None:
        rank = DELIVERY_RANK[status]
        order = status_at.timestamp() * 10 + rank
        result = await self.collection.update_one(
            {
                "outgoing_message_id": outgoing_message_id,
                "processing_status": "accepted",
                "delivery_status": {"$ne": "read"},
                "$or": [
                    {"delivery_status_order": {"$exists": False}},
                    {"delivery_status_order": None},
                    {"delivery_status_order": {"$lt": order}},
                ],
            },
            {"$set": {
                "delivery_status": status,
                "delivery_status_at": status_at,
                "delivery_status_rank": rank,
                "delivery_status_order": order,
            }},
        )
        if result.modified_count:
            outgoing = await self.collection.find_one({"outgoing_message_id": outgoing_message_id})
            reminder_id = outgoing.get("scheduled_reminder_id") if outgoing else None
            if reminder_id:
                reminder_status = "delivered" if status in {"delivered", "read"} else "accepted" if status == "sent" else "failed"
                await self.reminders.update_one(
                    {"reminder_id": reminder_id, "status": {"$in": ["queued", "accepted"]}},
                    {"$set": {"status": reminder_status, "updated_at": datetime.now(timezone.utc)}},
                )
            summary_id = outgoing.get("scheduled_summary_id") if outgoing else None
            if summary_id:
                summary_status = "delivered" if status in {"delivered", "read"} else "accepted" if status == "sent" else "failed"
                await self.summaries.update_one(
                    {"summary_id": summary_id, "status": {"$in": ["queued", "accepted"]}},
                    {"$set": {"status": summary_status, "suppression_reason": "meta_delivery_failed" if status == "failed" else None,
                              "updated_at": datetime.now(timezone.utc)}},
                )


class WhatsAppRecipientPreferenceRepository:
    def __init__(self, database):
        self.collection = database["whatsapp_recipient_preferences"]

    async def ensure_indexes(self):
        await self.collection.create_index(
            [("business_account_id", ASCENDING), ("receiving_phone_number_id", ASCENDING), ("recipient_phone_number", ASCENDING)],
            unique=True,
            name="uq_whatsapp_recipient_preference_scope",
        )

    async def is_opted_out(self, business_account_id: str, receiving_phone_number_id: str, recipient_phone_number: str) -> bool:
        document = await self.collection.find_one({
            "business_account_id": business_account_id,
            "receiving_phone_number_id": receiving_phone_number_id,
            "recipient_phone_number": recipient_phone_number,
        })
        return bool(document and document.get("opted_out"))

    async def set_opt_out(self, business_account_id: str, receiving_phone_number_id: str, recipient_phone_number: str, opted_out: bool, *, now: datetime | None = None) -> None:
        now = now or datetime.now(timezone.utc)
        query = {
            "business_account_id": business_account_id,
            "receiving_phone_number_id": receiving_phone_number_id,
            "recipient_phone_number": recipient_phone_number,
        }
        existing = await self.collection.find_one(query)
        if existing is not None:
            await self.collection.update_one(query, {"$set": {"opted_out": opted_out, "updated_at": now}})
        else:
            try:
                await self.collection.insert_one({**query, "opted_out": opted_out, "updated_at": now})
            except DuplicateKeyError:
                await self.collection.update_one(query, {"$set": {"opted_out": opted_out, "updated_at": now}})
