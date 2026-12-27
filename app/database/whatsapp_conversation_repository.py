"""Asynchronous MongoDB persistence for scoped WhatsApp conversations."""

from datetime import datetime, timedelta, timezone

from pymongo import ASCENDING, ReturnDocument
from pymongo.errors import DuplicateKeyError

from app.schemas.whatsapp_conversation import (
    ConversationIdentity,
    ConversationState,
    TemporaryRegistrationData,
    WhatsAppConversation,
)

ACTIVE_STATES = [
    ConversationState.NEW.value,
    ConversationState.AWAITING_NAME.value,
    ConversationState.AWAITING_DEPARTMENT.value,
    ConversationState.AWAITING_SEMESTER.value,
    ConversationState.AWAITING_SUBJECTS.value,
    ConversationState.AWAITING_STUDY_PREFERENCES.value,
    ConversationState.AWAITING_CONFIRMATION.value,
]


class WhatsAppConversationRepository:
    def __init__(self, database):
        self.collection = database["whatsapp_conversations"]

    async def ensure_indexes(self) -> None:
        await self.collection.create_index(
            [
                ("business_account_id", ASCENDING),
                ("receiving_phone_number_id", ASCENDING),
                ("identity_kind", ASCENDING),
                ("identity_key", ASCENDING),
            ],
            unique=True,
            partialFilterExpression={"is_active": True},
            name="uq_active_whatsapp_conversation_identity",
        )
        await self.collection.create_index(
            [("is_active", ASCENDING), ("expires_at", ASCENDING)],
            name="ix_whatsapp_conversation_expiration",
        )

    async def expire_due_conversations(self, *, now: datetime | None = None) -> int:
        now = now or datetime.now(timezone.utc)
        result = await self.collection.update_many(
            {
                "is_active": True,
                "expires_at": {"$lte": now},
                "finalization_status": {"$ne": "in_progress"},
            },
            {
                "$set": {
                    "is_active": False,
                    "current_state": ConversationState.EXPIRED.value,
                    "updated_at": now,
                },
                "$inc": {"state_version": 1},
            },
        )
        return result.modified_count

    @staticmethod
    def _identity_query(identity: ConversationIdentity) -> dict:
        return {
            "business_account_id": identity.business_account_id,
            "receiving_phone_number_id": identity.receiving_phone_number_id,
            "identity_kind": identity.identity_kind,
            "identity_key": identity.identity_key,
        }

    async def get_active(
        self,
        identity: ConversationIdentity,
        *,
        now: datetime | None = None,
    ) -> WhatsAppConversation | None:
        now = now or datetime.now(timezone.utc)
        await self.expire_due_conversations(now=now)
        document = await self.collection.find_one(
            {
                **self._identity_query(identity),
                "is_active": True,
                "$or": [
                    {"expires_at": {"$gt": now}},
                    {"finalization_status": "in_progress"},
                ],
            }
        )
        return WhatsAppConversation.model_validate(document) if document else None

    async def find_by_identity_and_message(
        self,
        identity: ConversationIdentity,
        message_id: str,
    ) -> WhatsAppConversation | None:
        document = await self.collection.find_one(
            {
                **self._identity_query(identity),
                "$or": [
                    {"processed_message_ids": message_id},
                    {"last_processed_message_id": message_id},
                ],
            }
        )
        return WhatsAppConversation.model_validate(document) if document else None

    async def create_or_get_active(
        self,
        conversation: WhatsAppConversation,
        *,
        now: datetime | None = None,
    ) -> tuple[WhatsAppConversation, bool]:
        now = now or datetime.now(timezone.utc)
        await self.expire_due_conversations(now=now)
        try:
            await self.collection.insert_one(conversation.model_dump(mode="python"))
            return conversation, True
        except DuplicateKeyError:
            existing = await self.collection.find_one(
                {
                    "business_account_id": conversation.business_account_id,
                    "receiving_phone_number_id": conversation.receiving_phone_number_id,
                    "identity_kind": conversation.identity_kind,
                    "identity_key": conversation.identity_key,
                    "is_active": True,
                    "expires_at": {"$gt": now},
                }
            )
            if existing is None:
                raise
            return WhatsAppConversation.model_validate(existing), False

    async def get_by_id(self, conversation_id: str) -> WhatsAppConversation | None:
        document = await self.collection.find_one({"conversation_id": conversation_id})
        return WhatsAppConversation.model_validate(document) if document else None

    async def attach_verified_student(
        self,
        conversation: WhatsAppConversation,
        *,
        student_id: str,
        now: datetime | None = None,
    ) -> WhatsAppConversation | None:
        """Atomically upgrade only the same active identity's unverified conversation."""
        now = now or datetime.now(timezone.utc)
        document = await self.collection.find_one_and_update(
            {
                "conversation_id": conversation.conversation_id,
                **{
                    key: getattr(conversation, key)
                    for key in (
                        "business_account_id",
                        "receiving_phone_number_id",
                        "identity_kind",
                        "identity_key",
                    )
                },
                "is_active": True,
                "state_version": conversation.state_version,
                "linked_student_id": None,
                "identity_linkage_status": "unverified",
                "expires_at": {"$gt": now},
            },
            {
                "$set": {
                    "linked_student_id": student_id,
                    "identity_linkage_status": "verified",
                    "updated_at": now,
                },
                "$inc": {"state_version": 1},
            },
            return_document=ReturnDocument.AFTER,
        )
        return WhatsAppConversation.model_validate(document) if document else None

    async def update_state(
        self,
        conversation_id: str,
        *,
        expected_version: int,
        message_id: str,
        next_state: ConversationState,
        expiration_seconds: int,
        temporary_registration_data: TemporaryRegistrationData | None = None,
        previous_state: ConversationState | None = None,
        reply_text: str | None = None,
        message_timestamp: datetime | None = None,
        now: datetime | None = None,
    ) -> WhatsAppConversation | None:
        now = now or datetime.now(timezone.utc)
        changes = {
            "current_state": next_state.value,
            "is_active": next_state in {
                ConversationState.NEW,
                ConversationState.AWAITING_NAME,
                ConversationState.AWAITING_DEPARTMENT,
                ConversationState.AWAITING_SEMESTER,
                ConversationState.AWAITING_SUBJECTS,
                ConversationState.AWAITING_STUDY_PREFERENCES,
                ConversationState.AWAITING_CONFIRMATION,
            },
            "last_processed_message_id": message_id,
            "updated_at": now,
            "expires_at": now + timedelta(seconds=expiration_seconds),
        }
        if message_timestamp is not None:
            changes["last_processed_message_timestamp"] = message_timestamp
        if temporary_registration_data is not None:
            changes["temporary_registration_data"] = temporary_registration_data.model_dump(mode="python")
        message_result = None
        if reply_text is not None:
            message_result = {
                "message_id": message_id,
                "previous_state": (previous_state or next_state).value,
                "current_state": next_state.value,
                "reply_text": reply_text,
                "registration_completed": next_state == ConversationState.COMPLETED,
                "message_timestamp": message_timestamp,
            }
        return await self._conditional_update(
            conversation_id,
            expected_version=expected_version,
            message_id=message_id,
            changes=changes,
            message_result=message_result,
            message_timestamp=message_timestamp,
            now=now,
        )

    async def reset(
        self,
        conversation_id: str,
        *,
        expected_version: int,
        message_id: str,
        expiration_seconds: int,
        previous_state: ConversationState | None = None,
        reply_text: str | None = None,
        message_timestamp: datetime | None = None,
        now: datetime | None = None,
    ) -> WhatsAppConversation | None:
        now = now or datetime.now(timezone.utc)
        changes = {
            "current_state": ConversationState.NEW.value,
            "temporary_registration_data": TemporaryRegistrationData().model_dump(mode="python"),
            "last_processed_message_id": message_id,
            "updated_at": now,
            "expires_at": now + timedelta(seconds=expiration_seconds),
        }
        if message_timestamp is not None:
            changes["last_processed_message_timestamp"] = message_timestamp
        message_result = None
        if reply_text is not None:
            message_result = {
                "message_id": message_id,
                "previous_state": (previous_state or ConversationState.NEW).value,
                "current_state": ConversationState.NEW.value,
                "reply_text": reply_text,
                "message_timestamp": message_timestamp,
            }
        return await self._conditional_update(
            conversation_id,
            expected_version=expected_version,
            message_id=message_id,
            changes=changes,
            message_result=message_result,
            message_timestamp=message_timestamp,
            now=now,
        )

    async def cancel(
        self,
        conversation_id: str,
        *,
        expected_version: int,
        message_id: str,
        expiration_seconds: int,
        previous_state: ConversationState | None = None,
        reply_text: str | None = None,
        message_timestamp: datetime | None = None,
        now: datetime | None = None,
    ) -> WhatsAppConversation | None:
        return await self.update_state(
            conversation_id,
            expected_version=expected_version,
            message_id=message_id,
            next_state=ConversationState.CANCELLED,
            expiration_seconds=expiration_seconds,
            temporary_registration_data=TemporaryRegistrationData(),
            previous_state=previous_state,
            reply_text=reply_text,
            message_timestamp=message_timestamp,
            now=now,
        )

    async def claim_registration_finalization(
        self,
        conversation_id: str,
        *,
        expected_version: int,
        message_id: str,
        operation_id: str,
        expiration_seconds: int,
        message_timestamp: datetime | None = None,
        now: datetime | None = None,
    ) -> WhatsAppConversation | None:
        now = now or datetime.now(timezone.utc)
        query = {
            "conversation_id": conversation_id,
            "current_state": ConversationState.AWAITING_CONFIRMATION.value,
            "finalization_status": {"$ne": "in_progress"},
            "is_active": True,
            "expires_at": {"$gt": now},
            "state_version": expected_version,
            "processed_message_ids": {"$ne": message_id},
        }
        if message_timestamp is not None:
            query["$or"] = [
                {"last_processed_message_timestamp": {"$exists": False}},
                {"last_processed_message_timestamp": None},
                {"last_processed_message_timestamp": {"$lte": message_timestamp}},
            ]
        changes = {
            "finalization_status": "in_progress",
            "finalization_operation_id": operation_id,
            "finalization_message_id": message_id,
            "last_processed_message_id": message_id,
            "updated_at": now,
            "expires_at": now + timedelta(seconds=expiration_seconds),
        }
        if message_timestamp is not None:
            changes["last_processed_message_timestamp"] = message_timestamp
        document = await self.collection.find_one_and_update(
            query,
            {
                "$set": changes,
                "$inc": {"state_version": 1},
                "$addToSet": {"processed_message_ids": message_id},
            },
            return_document=ReturnDocument.AFTER,
        )
        return WhatsAppConversation.model_validate(document) if document else None

    async def finish_registration(
        self,
        conversation_id: str,
        *,
        expected_version: int,
        message_id: str,
        operation_id: str,
        reply_text: str = "Your profile has been created. Registration is complete.",
        message_timestamp: datetime | None = None,
        now: datetime | None = None,
    ) -> WhatsAppConversation | None:
        now = now or datetime.now(timezone.utc)
        document = await self.collection.find_one_and_update(
            {
                "conversation_id": conversation_id,
                "current_state": ConversationState.AWAITING_CONFIRMATION.value,
                "finalization_status": "in_progress",
                "finalization_operation_id": operation_id,
                "finalization_message_id": message_id,
                "state_version": expected_version,
                "is_active": True,
            },
            {
                "$set": {
                    "current_state": ConversationState.COMPLETED.value,
                    "is_active": False,
                    "finalization_status": "completed",
                    "temporary_registration_data": TemporaryRegistrationData().model_dump(mode="python"),
                    "updated_at": now,
                    "last_processed_message_timestamp": message_timestamp,
                },
                "$inc": {"state_version": 1},
                "$addToSet": {
                    "processed_message_results": {
                        "message_id": message_id,
                        "previous_state": ConversationState.AWAITING_CONFIRMATION.value,
                        "current_state": ConversationState.COMPLETED.value,
                        "reply_text": reply_text,
                        "registration_completed": True,
                        "message_timestamp": message_timestamp,
                    }
                },
            },
            return_document=ReturnDocument.AFTER,
        )
        return WhatsAppConversation.model_validate(document) if document else None

    async def abort_registration_finalization(
        self,
        conversation_id: str,
        *,
        expected_version: int,
        operation_id: str,
        now: datetime | None = None,
    ) -> bool:
        now = now or datetime.now(timezone.utc)
        result = await self.collection.update_one(
            {
                "conversation_id": conversation_id,
                "current_state": ConversationState.AWAITING_CONFIRMATION.value,
                "finalization_status": "in_progress",
                "finalization_operation_id": operation_id,
                "state_version": expected_version,
                "is_active": True,
            },
            {
                "$set": {"finalization_status": "not_started", "updated_at": now},
                "$unset": {"finalization_operation_id": "", "finalization_message_id": ""},
                "$inc": {"state_version": 1},
            },
        )
        return result.modified_count == 1

    async def _conditional_update(
        self,
        conversation_id: str,
        *,
        expected_version: int,
        message_id: str,
        changes: dict,
        now: datetime,
        message_result: dict | None = None,
        message_timestamp: datetime | None = None,
    ) -> WhatsAppConversation | None:
        query = {
            "conversation_id": conversation_id,
            "is_active": True,
            "expires_at": {"$gt": now},
            "state_version": expected_version,
            "processed_message_ids": {"$ne": message_id},
        }
        if message_timestamp is not None:
            query["$or"] = [
                {"last_processed_message_timestamp": {"$exists": False}},
                {"last_processed_message_timestamp": None},
                {"last_processed_message_timestamp": {"$lte": message_timestamp}},
            ]
        update = {"$set": changes, "$inc": {"state_version": 1}, "$addToSet": {"processed_message_ids": message_id}}
        if message_result is not None:
            update["$addToSet"]["processed_message_results"] = message_result
        return_document = await self.collection.find_one_and_update(
            query,
            update,
            return_document=ReturnDocument.AFTER,
        )
        return WhatsAppConversation.model_validate(return_document) if return_document else None
