"""Composition root for internal academic tools and agent context."""

from app.ai.academic_tools import create_academic_tool_registry
from app.ai.tool_registry import ToolDispatcher
from app.database.academic_record_repository import AcademicRecordRepository
from app.database.exam_repository import ExamRepository
from app.database.student_repository import StudentRepository
from app.database.study_plan_repository import StudyPlanRepository
from app.database.reminder_repository import ReminderRepository, SchedulerJobRepository
from app.database.student_memory_repository import StudentMemoryRepository
from app.services.academic_context_service import AcademicContextService
from app.services.academic_management_service import AcademicManagementService
from app.services.ai_agent_orchestrator import AgentOrchestrator
from app.services.exam_management_service import ExamManagementService
from app.services.study_planning_service import StudyPlanningService
from app.services.reminder_service import ReminderService
from app.services.mongo_agent_memory_store import MongoAgentMemoryStore
from app.services.academic_learning_factory import create_academic_learning_services
from app.config import settings


def create_academic_agent(database, classifier, *, memory_store=None) -> AgentOrchestrator:
    """Compose a verified, internal agent without registering an HTTP route or worker."""
    students = StudentRepository(database)
    academic_service = AcademicManagementService(AcademicRecordRepository(database), students)
    exam_service = ExamManagementService(ExamRepository(database), students)
    context_service = AcademicContextService(students, academic_service, exam_service)
    planner = StudyPlanningService(StudyPlanRepository(database), context_service)
    reminder_repo = ReminderRepository(database)
    scheduler_jobs = SchedulerJobRepository(database)
    reminder_service = ReminderService(reminder_repo, students, academic_service, exam_service,
                                       StudyPlanRepository(database), scheduler_jobs, config=settings)
    memory_repository = StudentMemoryRepository(database)
    if memory_store is None:
        memory_store = MongoAgentMemoryStore(
            memory_repository,
            turn_limit=settings.agent_memory_turn_limit,
            ttl_seconds=settings.agent_memory_retention_days * 86_400,
        )
    progress_service, recommendation_service, adaptive_planner, _feedback_repo = create_academic_learning_services(
        database, students, academic_service, StudyPlanRepository(database), context_service, planner, config=settings)
    registry = create_academic_tool_registry(academic_service, exam_service, planner, reminder_service,
                                             progress_service, adaptive_planner)
    agent = AgentOrchestrator(
        classifier,
        ToolDispatcher(registry),
        context_provider=context_service,
        memory_store=memory_store,
    )
    agent.recommendation_service = recommendation_service
    agent.progress_service = progress_service
    agent.study_planning_service = planner
    agent.adaptive_planner = adaptive_planner
    return agent
