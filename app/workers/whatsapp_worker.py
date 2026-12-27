"""Standalone polling worker for persisted incoming WhatsApp messages."""

import asyncio
import signal
import socket
from uuid import uuid4

from pymongo import AsyncMongoClient

from app.config import settings
from app.database.student_repository import StudentRepository
from app.database.whatsapp_incoming_message_repository import WhatsAppIncomingMessageRepository
from app.database.whatsapp_student_identity_repository import WhatsAppStudentIdentityRepository
from app.database.whatsapp_conversation_repository import WhatsAppConversationRepository
from app.database.whatsapp_outgoing_message_repository import (
    WhatsAppOutgoingMessageRepository,
    WhatsAppRecipientPreferenceRepository,
)
from app.services.student_service import StudentService
from app.services.whatsapp_conversation_service import ConversationStateService
from app.services.student_registration_service import StudentRegistrationService
from app.services.whatsapp_message_router_service import WhatsAppMessageRouterService
from app.services.whatsapp_message_processing_service import WhatsAppMessageProcessingService
from app.services.student_identification_service import StudentIdentificationService


async def run_worker_loop(processing_service, stop_event: asyncio.Event, polling_interval: float) -> None:
    """Poll until shutdown; wait when idle or when MongoDB temporarily fails."""
    while not stop_event.is_set():
        try:
            did_work = await processing_service.process_one()
        except Exception:
            # Keep the worker alive through transient database/processing infrastructure errors.
            did_work = False
        if not did_work and not stop_event.is_set():
            try:
                await asyncio.wait_for(stop_event.wait(), timeout=polling_interval)
            except TimeoutError:
                pass


async def run_database_worker(stop_event: asyncio.Event) -> None:
    if not settings.mongodb_uri:
        raise RuntimeError("MONGODB_URI must be configured to run the WhatsApp worker")

    client = AsyncMongoClient(
        settings.mongodb_uri,
        serverSelectionTimeoutMS=3000,
        connectTimeoutMS=3000,
        tz_aware=True,
    )
    try:
        await client.admin.command("ping")
        database = client[settings.mongodb_db_name]
        repository = WhatsAppIncomingMessageRepository(database)
        await repository.ensure_indexes()
        student_repository = StudentRepository(database)
        await student_repository.ensure_indexes()
        identity_repository = WhatsAppStudentIdentityRepository(database)
        await identity_repository.ensure_indexes()
        await WhatsAppConversationRepository(database).ensure_indexes()
        outgoing_repository = WhatsAppOutgoingMessageRepository(database)
        await outgoing_repository.ensure_indexes()
        preference_repository = WhatsAppRecipientPreferenceRepository(database)
        await preference_repository.ensure_indexes()
        worker_id = f"{socket.gethostname()}-{uuid4().hex[:12]}"
        identification_service = StudentIdentificationService(student_repository, identity_repository)
        conversation_service = ConversationStateService(
            WhatsAppConversationRepository(database),
            settings.whatsapp_conversation_expiration_seconds,
        )
        registration_service = StudentRegistrationService(
            conversation_service,
            StudentService(student_repository),
        )
        router_service = WhatsAppMessageRouterService(
            identification_service,
            registration_service,
            conversation_service,
            outgoing_repository,
            preference_repository,
            config=settings,
        )
        service = WhatsAppMessageProcessingService(
            repository,
            processor=router_service,
            worker_id=worker_id,
        )
        await run_worker_loop(service, stop_event, settings.whatsapp_worker_poll_interval_seconds)
    finally:
        await client.close()


async def async_main() -> None:
    stop_event = asyncio.Event()
    loop = asyncio.get_running_loop()

    def request_shutdown(signum, frame) -> None:
        loop.call_soon_threadsafe(stop_event.set)

    signal.signal(signal.SIGINT, request_shutdown)
    if hasattr(signal, "SIGTERM"):
        signal.signal(signal.SIGTERM, request_shutdown)
    await run_database_worker(stop_event)


def main() -> None:
    asyncio.run(async_main())


if __name__ == "__main__":
    main()
