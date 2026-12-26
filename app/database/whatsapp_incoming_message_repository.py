"""Async MongoDB repository for minimal incoming WhatsApp message records."""

from pymongo import ASCENDING
from pymongo.errors import DuplicateKeyError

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
