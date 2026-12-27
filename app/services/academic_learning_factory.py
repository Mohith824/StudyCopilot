"""Composition helper for adaptive scheduling and personalized recommendations."""

from app.database.recommendation_feedback_repository import RecommendationFeedbackRepository
from app.database.student_memory_repository import StudentMemoryRepository
from app.services.academic_recommendation_service import AcademicRecommendationService
from app.services.adaptive_scheduling_service import AdaptiveSchedulingService
from app.services.student_progress_service import StudentProgressService


def create_academic_learning_services(database, students, academics, plans, context, planner, *, config, clock=None):
    memory = StudentMemoryRepository(database)
    feedback = RecommendationFeedbackRepository(database)
    progress = StudentProgressService(students, academics, plans, clock=clock)
    recommendations = AcademicRecommendationService(
        context, plans, progress, memory, feedback,
        minimum_completion_samples=config.adaptive_min_completion_samples,
        completion_observation_days=config.adaptive_observation_window_days,
        result_limit=config.academic_recommendation_limit, clock=clock,
    )
    progress.recommendations = recommendations
    adaptive = AdaptiveSchedulingService(
        planner, plans, memory, recommendations,
        observation_window_days=config.adaptive_observation_window_days,
        half_life_days=config.adaptive_half_life_days,
        minimum_session_samples=config.adaptive_min_session_samples,
        maximum_adjustment_percent=config.adaptive_max_adjustment_percent,
        clock=clock,
    )
    return progress, recommendations, adaptive, feedback
