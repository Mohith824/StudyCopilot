"""Deterministic, bounded adaptation around the existing study planner."""

from datetime import datetime, timedelta, timezone
import math

from app.schemas.adaptive_learning import AdaptiveAdjustment


class AdaptiveSchedulingService:
    def __init__(self, planner, plans, memory_repository, recommendations, *, observation_window_days=90,
                 half_life_days=30, minimum_session_samples=3, maximum_adjustment_percent=20, clock=None):
        if observation_window_days < 7 or half_life_days < 1 or minimum_session_samples < 2:
            raise ValueError("invalid adaptive observation settings")
        if not 1 <= maximum_adjustment_percent <= 40:
            raise ValueError("adaptive adjustment bound must be between 1 and 40 percent")
        self.planner = planner
        self.plans = plans
        self.memory_repository = memory_repository
        self.recommendations = recommendations
        self.observation_window_days = observation_window_days
        self.half_life_days = half_life_days
        self.minimum_session_samples = minimum_session_samples
        self.maximum_adjustment_percent = maximum_adjustment_percent / 100
        self.clock = clock or (lambda: datetime.now(timezone.utc))

    async def preview(self, student_id: str, *, period: str, start_date, available_minutes: int,
                      subjects: list[str], preferences: dict[str, str], priority_overrides=None):
        context = await self.planner._context(student_id)
        now = self.clock().astimezone(timezone.utc)
        docs = await self.plans.list_for_student(student_id, limit=1000)
        sessions = _unique_sessions(docs)
        cutoff = now - timedelta(days=self.observation_window_days)
        observations = []
        for session in sessions:
            completed_at = _aware(session.get("completed_at"))
            planned = session.get("planned_duration_minutes")
            actual = session.get("actual_completed_minutes")
            if (session.get("state") == "completed" and completed_at and cutoff <= completed_at <= now
                    and isinstance(planned, int) and planned > 0 and isinstance(actual, int) and actual >= 0):
                age_days = max(0, (now - completed_at).total_seconds() / 86400)
                weight = math.exp(-math.log(2) * age_days / self.half_life_days)
                observations.append((session, actual / planned, weight))

        lower = 1 - self.maximum_adjustment_percent
        upper = 1 + self.maximum_adjustment_percent
        enough = len(observations) >= self.minimum_session_samples
        weighted_ratio = (sum(ratio * weight for _, ratio, weight in observations) / sum(weight for _, _, weight in observations)
                          if enough else 1.0)
        factor = min(upper, max(lower, weighted_ratio)) if enough else 1.0
        adjustments = []
        adapted_block = None
        effective_minutes = available_minutes
        workload_adjustments = {}
        overrides = dict(priority_overrides or {})
        facts = await self.memory_repository.list_facts(student_id, now=now, limit=100)
        subject_lookup = {subject.casefold(): subject for subject in context.subjects}
        difficult = sorted({subject_lookup[fact.subject.casefold()] for fact in facts
                            if fact.kind == "difficult_subject" and fact.subject
                            and fact.provenance == "explicit_student" and fact.subject.casefold() in subject_lookup})
        preferred_subjects = sorted({subject_lookup[fact.subject.casefold()] for fact in facts
                                     if fact.kind == "subject_preference" and fact.subject
                                     and fact.provenance == "explicit_student" and fact.subject.casefold() in subject_lookup})
        duration_preference = next((fact for fact in sorted(facts, key=lambda item: item.updated_at, reverse=True)
                                    if fact.kind == "preferred_study_duration" and fact.duration_minutes
                                    and fact.provenance == "explicit_student"), None)

        if enough:
            adapted_block = min(90, max(20, round(self.planner.session_block_minutes * factor)))
            adjustments.append(AdaptiveAdjustment(kind="session_duration", label="recent completed sessions",
                factor=round(factor, 3), sample_count=len(observations),
                explanation="Bounded, recency-weighted ratio of explicitly logged actual to planned session minutes."))
            if factor < 1:
                effective_minutes = min(available_minutes, max(1, round(available_minutes * factor)))
                adjustments.append(AdaptiveAdjustment(kind="daily_target", label="requested available minutes",
                    factor=round(factor, 3), sample_count=len(observations),
                    explanation="Reduced the proposal target to reflect repeated explicitly logged session durations; the requested availability remains a hard ceiling."))
            subject_ratios = {}
            for subject in context.subjects:
                rows = [(ratio, weight) for session, ratio, weight in observations if session.get("subject") == subject]
                if len(rows) >= self.minimum_session_samples:
                    subject_ratios[subject] = min(upper, max(lower,
                        sum(value * weight for value, weight in rows) / sum(weight for _, weight in rows)))
            for record in [*context.tasks, *context.assignments, *context.exams]:
                estimate_factor = subject_ratios.get(record.subject)
                if estimate_factor is not None and record.estimated_minutes is not None:
                    workload_adjustments[record.source_record_id] = max(1, round(record.estimated_minutes * estimate_factor))
            if workload_adjustments:
                adjustments.append(AdaptiveAdjustment(kind="workload_estimate", label="subjects with sufficient duration history",
                    factor=round(sum(subject_ratios.values()) / len(subject_ratios), 3),
                    sample_count=sum(1 for session, _, _ in observations if session.get("subject") in subject_ratios),
                    explanation="Adjusted estimates within the configured bound using logged study duration ratios; source records remain unchanged."))

        if duration_preference is not None:
            preferred_block = min(90, max(20, duration_preference.duration_minutes))
            preferred_block = min(round(self.planner.session_block_minutes * upper),
                                  max(round(self.planner.session_block_minutes * lower), preferred_block))
            adapted_block = preferred_block
            adjustments.append(AdaptiveAdjustment(kind="session_duration", label="explicit preferred study duration",
                factor=round(preferred_block / self.planner.session_block_minutes, 3), sample_count=1,
                explanation="Uses the student's explicit duration preference, bounded to 20–90 minutes."))

        focused_subjects = sorted(set(difficult) | set(preferred_subjects))
        if focused_subjects:
            for record in [*context.tasks, *context.assignments, *context.exams]:
                if record.subject in focused_subjects and record.title not in overrides:
                    overrides[record.title] = "high"
            adjustments.append(AdaptiveAdjustment(kind="subject_allocation", label="student-declared difficult subjects",
                factor=1.1, sample_count=len(focused_subjects),
                explanation="Explicit subject preferences and student-declared difficult subjects receive higher deterministic priority; no ability inference is made."))
            adjustments.append(AdaptiveAdjustment(kind="task_priority", label="explicit subject declarations",
                factor=1.1, sample_count=len(focused_subjects),
                explanation="Matching active records use the planner's existing high-priority score input."))

        preview = await self.planner.preview(student_id, period=period, start_date=start_date,
            available_minutes=effective_minutes, subjects=subjects, preferences=preferences,
            priority_overrides=overrides, adaptive_session_block_minutes=adapted_block,
            adaptive_workload_adjustments=workload_adjustments)
        recommendations = await self.recommendations.generate(student_id, period="weekly")
        plan = preview.plan.model_copy(update={
            "adaptive_mode": "adapted" if enough or focused_subjects or duration_preference else "baseline",
            "adaptive_adjustments": adjustments,
            "recommendations": recommendations,
        })
        return preview.model_copy(update={"plan": plan})

    async def save_preview(self, student_id: str, preview, operation_id: str):
        return await self.planner.save_preview(student_id, preview, operation_id)


def _unique_sessions(documents):
    rows = {}
    for doc in documents:
        for session in doc.get("current", {}).get("sessions", []):
            if session.get("session_id"):
                rows[session["session_id"]] = session
        for snapshot in doc.get("history", []):
            for session in snapshot.get("sessions", []):
                if session.get("session_id"):
                    rows.setdefault(session["session_id"], session)
    return list(rows.values())


def _aware(value):
    if isinstance(value, str):
        try: value = datetime.fromisoformat(value.replace("Z", "+00:00"))
        except ValueError: return None
    return value.astimezone(timezone.utc) if isinstance(value, datetime) and value.tzinfo else None
