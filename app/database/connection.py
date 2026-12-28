"""Optional asynchronous MongoDB connection lifecycle."""

from collections.abc import AsyncIterator
from contextlib import asynccontextmanager
import logging
from typing import Any

from fastapi import FastAPI
from fastapi import HTTPException, Request, status
from pymongo import AsyncMongoClient
from pymongo.errors import PyMongoError

from app.config import settings
from app.database.whatsapp_student_identity_repository import WhatsAppStudentIdentityRepository
from app.database.whatsapp_incoming_message_repository import WhatsAppIncomingMessageRepository
from app.database.whatsapp_conversation_repository import WhatsAppConversationRepository
from app.database.student_repository import StudentRepository
from app.database.academic_record_repository import AcademicRecordRepository
from app.database.exam_repository import ExamRepository
from app.database.study_plan_repository import StudyPlanRepository
from app.database.reminder_repository import ReminderRepository, SchedulerJobRepository
from app.database.academic_summary_repository import AcademicSummaryRepository
from app.database.student_memory_repository import StudentMemoryRepository
from app.database.recommendation_feedback_repository import RecommendationFeedbackRepository
from app.database.whatsapp_outgoing_message_repository import (
    WhatsAppOutgoingMessageRepository,
    WhatsAppRecipientPreferenceRepository,
)

logger = logging.getLogger(__name__)


def get_database(request: Request) -> Any:
    """Return the active database for routes, or a clear 503 if unavailable."""
    database = getattr(request.app.state, "database", None)
    if database is None or not getattr(request.app.state, "database_available", False):
        raise HTTPException(
            status_code=status.HTTP_503_SERVICE_UNAVAILABLE,
            detail="Database is unavailable",
        )
    return database


@asynccontextmanager
async def lifespan(app: FastAPI) -> AsyncIterator[None]:
    """Create one pooled client for the app lifetime and close it at shutdown."""
    app.state.mongo_client = None
    app.state.database = None
    if settings.mongodb_uri:
        client = None
        try:
            client = AsyncMongoClient(
                settings.mongodb_uri,
                serverSelectionTimeoutMS=15000,
                connectTimeoutMS=15000,
                tz_aware=True,
            )
            app.state.mongo_client = client
            app.state.database = client[settings.mongodb_db_name]
            await client.admin.command("ping")
            if getattr(app.state, "initialize_student_indexes", True):
                await StudentRepository(app.state.database).ensure_indexes()
            if getattr(app.state, "initialize_academic_indexes", True):
                await AcademicRecordRepository(app.state.database).ensure_indexes()
                await ExamRepository(app.state.database).ensure_indexes()
                await StudyPlanRepository(app.state.database).ensure_indexes()
                await ReminderRepository(app.state.database).ensure_indexes()
                await SchedulerJobRepository(app.state.database).ensure_indexes()
                await AcademicSummaryRepository(app.state.database).ensure_indexes()
                await StudentMemoryRepository(app.state.database).ensure_indexes()
                await RecommendationFeedbackRepository(app.state.database).ensure_indexes()
            await WhatsAppIncomingMessageRepository(app.state.database).ensure_indexes()
            await WhatsAppStudentIdentityRepository(app.state.database).ensure_indexes()
            await WhatsAppConversationRepository(app.state.database).ensure_indexes()
            await WhatsAppOutgoingMessageRepository(app.state.database).ensure_indexes()
            await WhatsAppRecipientPreferenceRepository(app.state.database).ensure_indexes()
            app.state.database_available = True
        except (PyMongoError, OSError, ValueError) as exc:
            app.state.database_available = False
            logger.warning("MongoDB startup unavailable (error_type=%s)", type(exc).__name__)
    else:
        app.state.database_available = False
    try:
        yield
    finally:
        if app.state.mongo_client is not None:
            await app.state.mongo_client.close()
