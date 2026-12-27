"""Deterministic, evidence-backed academic recommendations and feedback."""

from datetime import datetime, timedelta, timezone
import hashlib
from zoneinfo import ZoneInfo

from bson import ObjectId

from app.database.recommendation_feedback_repository import RecommendationFeedbackConflict
from app.schemas.adaptive_learning import (
    AcademicRecommendation, RecommendationEvidence, RecommendationFeedbackInput,
)


class AcademicRecommendationService:
    def __init__(self, context_provider, plans, progress_service, memory_repository, feedback_repository,
                 *, minimum_completion_samples=5, completion_observation_days=30, result_limit=5, clock=None):
        self.context_provider = context_provider
        self.plans = plans
        self.progress_service = progress_service
        self.memory_repository = memory_repository
        self.feedback_repository = feedback_repository
        self.minimum_completion_samples = minimum_completion_samples
        self.completion_observation_days = completion_observation_days
        self.result_limit = result_limit
        self.clock = clock or (lambda: datetime.now(timezone.utc))

    async def generate(self, student_id: str, *, period: str = "weekly", include_feedback: bool = False,
                       limit: int | None = None):
        if not ObjectId.is_valid(student_id):
            raise ValueError("verified student identifier is invalid")
        context = await self.context_provider.get_context(student_id)
        if context.student_id != student_id:
            raise ValueError("student context authorization failed")
        now = self.clock().astimezone(timezone.utc)
        zone = ZoneInfo(context.timezone)
        today = now.astimezone(zone).date()
        facts = await self.memory_repository.list_facts(student_id, now=now, limit=100)
        difficult = {fact.subject.casefold() for fact in facts if fact.kind == "difficult_subject"
                     and fact.subject and fact.provenance == "explicit_student"}
        candidates = []
        records = [*context.tasks, *context.assignments, *context.exams]
        for record in records:
            if not record.source_record_id or record.status in {"completed", "ready", "deleted"} or record.due_date is None:
                continue
            days = (record.due_date - today).days
            if record.record_type == "assignment" and days <= 3:
                kind = "urgent_assignment" if days <= 2 else "upcoming_commitment"
                candidates.append(self._record(kind, record, now, urgency=100 if days <= 0 else 90 if days <= 1 else 75,
                    action=f"Review the {record.title} deadline and schedule its remaining work.",
                    explanation=("This assignment is overdue based on its recorded date." if days < 0 else
                                 f"This assignment is due in {days} day(s) based on its recorded date.")))
            elif record.record_type == "exam" and 0 <= days <= 7:
                kind = "urgent_exam" if days <= 3 else "upcoming_commitment"
                candidates.append(self._record(kind, record, now, urgency=95 if days <= 1 else 80 if days <= 3 else 65,
                    action=f"Set aside preparation time for {record.title}.",
                    explanation=f"The recorded exam date is {record.due_date.isoformat()}; no exam time is assumed."))
            elif record.record_type in {"task", "assignment"} and 0 <= days <= 7:
                candidates.append(self._record("upcoming_commitment", record, now, urgency=55,
                    action=f"Plan time for {record.title} before its due date.",
                    explanation=f"This recorded academic item is due on {record.due_date.isoformat()}.") )
            if record.subject and record.subject.casefold() in difficult:
                candidates.append(self._record("difficult_subject", record, now, urgency=50,
                    action=f"Reserve a focused session for {record.subject} work on {record.title}.",
                    explanation="You explicitly identified this subject as difficult; this is not an assessment of ability.",
                    relevance=100, evidence_type="student_memory", evidence_ref=f"subject:{record.subject}",
                    evidence_detail="Explicit student-declared difficult subject."))

        represented_difficult = {fact.subject.casefold() for fact in facts if fact.kind == "difficult_subject"
                                 and fact.subject and fact.provenance == "explicit_student"}
        for fact in facts:
            if (fact.kind == "difficult_subject" and fact.subject and fact.provenance == "explicit_student"
                    and fact.subject.casefold() in represented_difficult
                    and not any(item.recommendation_type == "difficult_subject" and
                                any(ev.reference == f"subject:{fact.subject}" for ev in item.evidence)
                                for item in candidates)):
                candidates.append(AcademicRecommendation(
                    recommendation_id=_id("difficult_subject", ["subject", fact.subject.casefold()]),
                    recommendation_type="difficult_subject",
                    suggested_action=f"Consider a short review session for {fact.subject}.",
                    explanation="You explicitly identified this subject as difficult; this is not a judgment about ability.",
                    evidence=[RecommendationEvidence(source_type="student_memory", reference=f"subject:{fact.subject}",
                        detail="Explicit student-declared difficult subject.")],
                    generated_at=now, urgency_score=40, relevance_score=80, evidence_score=80,
                ))

        progress = await self.progress_service.report(student_id, period, include_recommendations=False)
        if progress.consistency_days_in_period >= 5 and progress.consistency_percent is not None and progress.consistency_percent < 40:
            candidates.append(AcademicRecommendation(
                recommendation_id=_id("study_consistency", [period]),
                recommendation_type="study_consistency",
                suggested_action="Choose a small, repeatable study slot on a few days this week.",
                explanation=(f"Recorded completed sessions occurred on {progress.consistency_active_days} of "
                             f"{progress.consistency_days_in_period} days in this {period} report. This describes logged engagement only."),
                evidence=[RecommendationEvidence(source_type="progress_metric", reference=f"{period}:{today.isoformat()}",
                    detail=f"{progress.consistency_active_days}/{progress.consistency_days_in_period} active days")],
                generated_at=now, urgency_score=35, relevance_score=60, evidence_score=70,
            ))
        historical_rate = (await self.progress_service.historical_completion_rate(
                               student_id, days=self.completion_observation_days)
                           if hasattr(self.progress_service, "historical_completion_rate") else {
                               "denominator": progress.completion_rate_denominator,
                               "percent": progress.completion_rate_percent,
                               "numerator": progress.completion_rate_numerator,
                           })
        if (historical_rate and historical_rate["denominator"] >= self.minimum_completion_samples
                and historical_rate["percent"] < 60):
            candidates.append(AcademicRecommendation(
                recommendation_id=_id("realistic_workload", [period]),
                recommendation_type="realistic_workload",
                suggested_action="Review the number of deadlines planned together and consider redistributing work.",
                explanation=(f"Recorded completion was {historical_rate['numerator']} of "
                             f"{historical_rate['denominator']} items due during fully elapsed dates. This does not indicate ability or mastery."),
                evidence=[RecommendationEvidence(source_type="progress_metric", reference=f"{period}:{today.isoformat()}",
                    detail=f"{historical_rate['numerator']}/{historical_rate['denominator']} due items completed by the end of the observation window")],
                generated_at=now, urgency_score=45, relevance_score=65, evidence_score=80,
            ))

        docs = await self.plans.list_for_student(student_id, limit=1000)
        seen_sessions = {}
        for doc in docs:
            for session in doc.get("current", {}).get("sessions", []):
                if session.get("session_id"):
                    seen_sessions[session["session_id"]] = session
            for prior in doc.get("history", []):
                for session in prior.get("sessions", []):
                    if session.get("session_id"):
                        seen_sessions.setdefault(session["session_id"], session)
        for session in seen_sessions.values():
            start = _aware(session.get("starts_at"))
            if session.get("state") == "skipped" or (session.get("state") == "pending" and start and start < now):
                reference = session["session_id"]
                candidates.append(AcademicRecommendation(
                    recommendation_id=_id("unfinished_session", [reference]),
                    recommendation_type="unfinished_session",
                    suggested_action=f"Review the unfinished {session.get('subject', 'study')} session and reschedule it if still needed.",
                    explanation="The saved session is skipped or has a start time in the past; no completion is inferred.",
                    evidence=[RecommendationEvidence(source_type="study_session", reference=reference,
                        detail=f"Saved session state: {session.get('state', 'unknown')}.")],
                    academic_record_references=[session["source_record_id"]] if session.get("source_record_id") else [],
                    generated_at=now, urgency_score=60, relevance_score=70, evidence_score=90,
                ))

        # Deduplicate candidates by deterministic ID, retaining the strongest evidence score.
        unique = {}
        for candidate in candidates:
            current = unique.get(candidate.recommendation_id)
            if current is None or candidate.rank_score > current.rank_score:
                unique[candidate.recommendation_id] = candidate
        feedback = await self.feedback_repository.list_for_student(student_id, list(unique))
        ranked = []
        for candidate in unique.values():
            saved = feedback.get(candidate.recommendation_id)
            if saved:
                if not include_feedback:
                    continue
                candidate = candidate.model_copy(update={"feedback_action": saved.action})
            ranked.append(candidate)
        return sorted(ranked, key=lambda item: (-item.rank_score, item.generated_at, item.recommendation_id))[:(limit or self.result_limit)]

    async def feedback(self, identity, value: RecommendationFeedbackInput):
        if not identity.verified or not identity.student_id or not ObjectId.is_valid(identity.student_id):
            raise PermissionError("verified student identity is required")
        current = await self.generate(identity.student_id, include_feedback=True, limit=100)
        if not any(item.recommendation_id == value.recommendation_id for item in current):
            raise ValueError("recommendation is not available for this student")
        return await self.feedback_repository.save(identity.student_id, value.recommendation_id,
            value.action, value.correction, expected_version=value.expected_version)

    @staticmethod
    def _record(kind, record, now, *, urgency, action, explanation, relevance=80,
                evidence_type="academic_record", evidence_ref=None, evidence_detail=None):
        ref = record.source_record_id
        return AcademicRecommendation(
            recommendation_id=_id(kind, [ref]), recommendation_type=kind, suggested_action=action,
            explanation=explanation,
            evidence=[RecommendationEvidence(source_type=evidence_type, reference=evidence_ref or ref,
                detail=evidence_detail or f"Recorded {record.record_type} due {record.due_date.isoformat()}.")],
            academic_record_references=[ref], generated_at=now, urgency_score=urgency,
            relevance_score=relevance, evidence_score=85,
        )


def _id(kind, refs):
    payload = kind + "\0" + "\0".join(sorted(str(ref) for ref in refs))
    return hashlib.sha256(payload.encode()).hexdigest()[:32]


def _aware(value):
    if isinstance(value, str):
        try: value = datetime.fromisoformat(value.replace("Z", "+00:00"))
        except ValueError: return None
    return value.astimezone(timezone.utc) if isinstance(value, datetime) and value.tzinfo else None
