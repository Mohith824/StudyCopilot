"""Standalone durable reminder scheduler: python -m app.workers.scheduler_worker."""

import asyncio
import logging
import signal
import socket
from datetime import datetime, timezone
from uuid import uuid4

from pymongo import AsyncMongoClient

from app.config import settings
from app.database.academic_record_repository import AcademicRecordRepository
from app.database.exam_repository import ExamRepository
from app.database.reminder_repository import ReminderRepository, SchedulerJobRepository
from app.database.academic_summary_repository import AcademicSummaryRepository
from app.database.student_repository import StudentRepository
from app.database.study_plan_repository import StudyPlanRepository
from app.services.academic_management_service import AcademicManagementService
from app.services.exam_management_service import ExamManagementService
from app.services.reminder_service import ReminderService
from app.services.academic_context_service import AcademicContextService
from app.services.study_planning_service import StudyPlanningService
from app.services.academic_summary_service import AcademicSummaryService
from app.services.academic_learning_factory import create_academic_learning_services
from app.database.recommendation_feedback_repository import RecommendationFeedbackRepository
from app.database.student_memory_repository import StudentMemoryRepository
from app.database.whatsapp_outgoing_message_repository import WhatsAppOutgoingMessageRepository, WhatsAppRecipientPreferenceRepository
from app.database.whatsapp_student_identity_repository import WhatsAppStudentIdentityRepository

logger = logging.getLogger(__name__)


class SchedulerWorker:
    def __init__(self, database, *, worker_id: str, config=settings, clock=None):
        self.database = database
        self.config = config
        self.clock = clock or (lambda: datetime.now(timezone.utc))
        self.students = StudentRepository(database)
        self.reminders = ReminderRepository(database)
        self.summaries = AcademicSummaryRepository(database)
        self.jobs = SchedulerJobRepository(database)
        self.outbox = WhatsAppOutgoingMessageRepository(database)
        self.identity_links = WhatsAppStudentIdentityRepository(database)
        self.recipient_preferences = WhatsAppRecipientPreferenceRepository(database)
        academics = AcademicManagementService(AcademicRecordRepository(database), self.students)
        exams = ExamManagementService(ExamRepository(database), self.students)
        self.academics = academics
        self.exams = exams
        self.plans = StudyPlanRepository(database)
        self.reminder_service = ReminderService(self.reminders, self.students, academics, exams,
                                                self.plans, self.jobs,
                                                config=config, clock=self.clock)
        context = AcademicContextService(self.students, academics, exams)
        planner = StudyPlanningService(self.plans, context, clock=self.clock)
        _progress, recommendations, _adaptive, _feedback = create_academic_learning_services(
            database, self.students, academics, self.plans, context, planner, config=config, clock=self.clock)
        self.summary_service = AcademicSummaryService(self.students, academics, exams, self.plans, planner,
            self.summaries, self.reminders, self.jobs, config=config, recommendations=recommendations, clock=self.clock)
        self.worker_id = worker_id
        self._student_cursor = None

    async def initialize(self):
        await self.students.ensure_indexes()
        await AcademicRecordRepository(self.database).ensure_indexes()
        await ExamRepository(self.database).ensure_indexes()
        await StudyPlanRepository(self.database).ensure_indexes()
        await self.reminders.ensure_indexes()
        await self.summaries.ensure_indexes()
        await self.jobs.ensure_indexes()
        await self.outbox.ensure_indexes()
        await self.identity_links.ensure_indexes()
        await self.recipient_preferences.ensure_indexes()
        await StudentMemoryRepository(self.database).ensure_indexes()
        await RecommendationFeedbackRepository(self.database).ensure_indexes()

    async def process_once(self):
        # Reconciliation is durable/idempotent, so a restart can rebuild missing
        # jobs from current records before claiming due work.
        query = {"is_deleted": {"$ne": True}}
        if self._student_cursor is not None:
            query["_id"] = {"$gt": self._student_cursor}
        cursor = self.database["students"].find(query).sort("_id").limit(self.config.scheduler_job_batch_size)
        students = await cursor.to_list(length=self.config.scheduler_job_batch_size)
        if students:
            self._student_cursor = students[-1]["_id"]
        else:
            # Wrap around so the first page is revisited after reaching the end.
            self._student_cursor = None
        for student in students:
            await self.reminder_service.reconcile_student(str(student["_id"]), self.jobs)
            await self.summary_service.reconcile_student(str(student["_id"]))
        now = self.clock().astimezone(timezone.utc)
        await self.jobs.recover_expired(now=now, max_attempts=self.config.scheduler_max_attempts)
        processed = 0
        while processed < self.config.scheduler_job_batch_size:
            job = await self.jobs.claim_next(self.worker_id, lease_seconds=self.config.scheduler_lease_seconds,
                                             max_attempts=self.config.scheduler_max_attempts, now=now)
            if not job:
                break
            processed += 1
            try:
                if job.get("job_type") in {"daily_briefing", "weekly_summary"}:
                    await self.summary_service.dispatch_job(job, self.jobs, self.outbox,
                                                            self.identity_links, self.recipient_preferences)
                else:
                    await self.reminder_service.dispatch_due_job(job, self.jobs, self.outbox,
                                                                 self.identity_links, self.recipient_preferences)
            except Exception:
                attempt = int(job.get("attempt_count", 1))
                if attempt >= self.config.scheduler_max_attempts:
                    delay = None
                else:
                    delay = min(self.config.scheduler_retry_base_seconds * 2 ** (attempt - 1),
                                self.config.scheduler_retry_max_seconds)
                await self.jobs.fail(job["job_id"], job["claim_token"], now=self.clock().astimezone(timezone.utc),
                                     error_code="scheduler_job_failed", delay_seconds=delay,
                                     max_attempts=self.config.scheduler_max_attempts)
        return processed


async def run_scheduler_loop(worker, stop_event: asyncio.Event, polling_interval: float):
    while not stop_event.is_set():
        try:
            await worker.process_once()
        except Exception as exc:
            # Fail closed and keep polling; individual jobs retain durable state.
            logger.warning("Scheduler worker iteration failed (error_type=%s)", type(exc).__name__)
        if not stop_event.is_set():
            try:
                await asyncio.wait_for(stop_event.wait(), timeout=polling_interval)
            except TimeoutError:
                pass


async def run_database_worker(stop_event):
    if not settings.mongodb_uri:
        raise RuntimeError("MONGODB_URI must be configured for the scheduler worker")
    client = AsyncMongoClient(settings.mongodb_uri, serverSelectionTimeoutMS=15000,
                              connectTimeoutMS=15000, tz_aware=True)
    try:
        await client.admin.command("ping")
        worker = SchedulerWorker(client[settings.mongodb_db_name],
                                 worker_id=f"{socket.gethostname()}-{uuid4().hex[:12]}")
        await worker.initialize()
        await run_scheduler_loop(worker, stop_event, settings.scheduler_poll_interval_seconds)
    finally:
        await client.close()


async def async_main():
    stop_event = asyncio.Event()
    loop = asyncio.get_running_loop()

    def shutdown(_signum, _frame):
        loop.call_soon_threadsafe(stop_event.set)

    signal.signal(signal.SIGINT, shutdown)
    if hasattr(signal, "SIGTERM"):
        signal.signal(signal.SIGTERM, shutdown)
    try:
        await run_database_worker(stop_event)
    except Exception as exc:
        logger.error("Scheduler worker stopped (error_type=%s)", type(exc).__name__)


def main():
    asyncio.run(async_main())


if __name__ == "__main__":
    main()
