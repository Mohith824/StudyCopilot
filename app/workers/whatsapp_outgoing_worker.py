"""Standalone worker for safely dispatching durable WhatsApp reply work."""

import asyncio
import logging
import signal
import socket
from uuid import uuid4

from pymongo import AsyncMongoClient

from app.config import settings
from app.database.student_repository import StudentRepository
from app.database.whatsapp_incoming_message_repository import WhatsAppIncomingMessageRepository
from app.database.whatsapp_outgoing_message_repository import (
    WhatsAppOutgoingMessageRepository,
    WhatsAppRecipientPreferenceRepository,
)
from app.database.whatsapp_student_identity_repository import WhatsAppStudentIdentityRepository
from app.database.reminder_repository import ReminderRepository
from app.database.academic_summary_repository import AcademicSummaryRepository
from app.database.academic_record_repository import AcademicRecordRepository
from app.database.exam_repository import ExamRepository
from app.database.study_plan_repository import StudyPlanRepository
from app.database.reminder_repository import SchedulerJobRepository
from app.services.academic_management_service import AcademicManagementService
from app.services.exam_management_service import ExamManagementService
from app.services.reminder_service import ReminderService
from app.services.academic_context_service import AcademicContextService
from app.services.study_planning_service import StudyPlanningService
from app.services.academic_summary_service import AcademicSummaryService
from app.services.academic_learning_factory import create_academic_learning_services
from app.database.student_memory_repository import StudentMemoryRepository
from app.database.recommendation_feedback_repository import RecommendationFeedbackRepository
from app.services.student_identification_service import StudentIdentificationService
from app.services.whatsapp_messaging_service import WhatsAppMessagingService
from app.services.whatsapp_outgoing_message_service import WhatsAppOutgoingMessageService

logger = logging.getLogger(__name__)


async def run_outgoing_loop(service, stop_event: asyncio.Event, polling_interval: float) -> None:
    while not stop_event.is_set():
        try:
            did_work = await service.process_one()
        except Exception as exc:
            logger.warning("Outgoing WhatsApp worker iteration failed (error_type=%s)", type(exc).__name__)
            did_work = False
        if not did_work and not stop_event.is_set():
            try:
                await asyncio.wait_for(stop_event.wait(), timeout=polling_interval)
            except TimeoutError:
                pass


async def run_database_worker(stop_event: asyncio.Event) -> None:
    if not settings.mongodb_uri:
        raise RuntimeError("MONGODB_URI must be configured to run the outgoing WhatsApp worker")
    client = AsyncMongoClient(
        settings.mongodb_uri,
        serverSelectionTimeoutMS=15000,
        connectTimeoutMS=15000,
        tz_aware=True,
    )
    try:
        await client.admin.command("ping")
        database = client[settings.mongodb_db_name]
        student_repository = StudentRepository(database)
        await student_repository.ensure_indexes()
        identity_repository = WhatsAppStudentIdentityRepository(database)
        await identity_repository.ensure_indexes()
        incoming_repository = WhatsAppIncomingMessageRepository(database)
        outgoing_repository = WhatsAppOutgoingMessageRepository(database)
        await outgoing_repository.ensure_indexes()
        preferences = WhatsAppRecipientPreferenceRepository(database)
        await preferences.ensure_indexes()
        reminder_repository = ReminderRepository(database)
        await reminder_repository.ensure_indexes()
        academic_repository = AcademicRecordRepository(database)
        await academic_repository.ensure_indexes()
        exam_repository = ExamRepository(database)
        await exam_repository.ensure_indexes()
        academics = AcademicManagementService(academic_repository, student_repository)
        exams = ExamManagementService(exam_repository, student_repository)
        plan_repository = StudyPlanRepository(database)
        await plan_repository.ensure_indexes()
        summary_repository = AcademicSummaryRepository(database)
        await summary_repository.ensure_indexes()
        await StudentMemoryRepository(database).ensure_indexes()
        await RecommendationFeedbackRepository(database).ensure_indexes()
        reminder_policy = ReminderService(
            reminder_repository, student_repository, academics, exams, plan_repository,
            SchedulerJobRepository(database), config=settings,
        )
        context_service = AcademicContextService(student_repository, academics, exams)
        planner = StudyPlanningService(plan_repository, context_service)
        _progress, recommendations, _adaptive, _feedback = create_academic_learning_services(
            database, student_repository, academics, plan_repository, context_service, planner, config=settings)
        summary_policy = AcademicSummaryService(student_repository, academics, exams, plan_repository, planner,
            summary_repository, reminder_repository, SchedulerJobRepository(database), config=settings,
            recommendations=recommendations)
        worker_id = f"{socket.gethostname()}-{uuid4().hex[:12]}"
        identification = StudentIdentificationService(student_repository, identity_repository)
        service = WhatsAppOutgoingMessageService(
            outgoing_repository,
            preferences,
            incoming_repository,
            WhatsAppMessagingService(config=settings),
            identification,
            config=settings,
            worker_id=worker_id,
            reminders=reminder_repository,
            identity_links=identity_repository,
            summaries=summary_repository,
            scheduled_source_validator=reminder_policy.is_source_current,
            scheduled_summary_validator=summary_policy.is_current,
        )
        await run_outgoing_loop(
            service,
            stop_event,
            settings.whatsapp_outgoing_worker_poll_interval_seconds,
        )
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
