"""Validated conversion and persistence orchestration for incoming messages."""

from app.database.whatsapp_incoming_message_repository import WhatsAppIncomingMessageRepository
from app.schemas.whatsapp import IncomingWhatsAppMessage, StoredWhatsAppIncomingMessage
from app.services.whatsapp_webhook_service import original_message_datetime


class WhatsAppMessageStorageService:
    def __init__(self, repository: WhatsAppIncomingMessageRepository):
        self.repository = repository

    async def store_many(self, messages: list[IncomingWhatsAppMessage]) -> tuple[int, int]:
        """Store each message idempotently and return (inserted, already-present)."""
        inserted_count = 0
        duplicate_count = 0
        for message in messages:
            record = StoredWhatsAppIncomingMessage(
                whatsapp_message_id=message.message_id,
                business_account_id=message.business_account_id,
                sender_phone_number=message.sender_phone_number,
                business_scoped_user_id=message.business_scoped_user_id,
                receiving_phone_number_id=message.receiving_phone_number_id or "",
                message_type=message.message_type,
                text_content=message.text_content,
                original_message_timestamp=original_message_datetime(message.timestamp),
                identity_conflict=message.identity_conflict,
            )
            if await self.repository.insert_if_new(record):
                inserted_count += 1
            else:
                duplicate_count += 1
        return inserted_count, duplicate_count
