"""Deterministic timezone-aware academic activity analytics."""

from datetime import date, datetime, time, timedelta, timezone
from zoneinfo import ZoneInfo

from app.database.student_progress_repository import StudentProgressRepository
from app.schemas.student_progress import DurationComparison, StudentProgressReport, SubjectProgress


class StudentProgressService:
    def __init__(self, students, academics, plans, *, recommendations=None, clock=None):
        self.repository = StudentProgressRepository(students, academics, plans)
        self.recommendations = recommendations
        self.clock = clock or (lambda: datetime.now(timezone.utc))

    async def report(self, student_id: str, period: str = "weekly", *, include_recommendations: bool = True) -> StudentProgressReport:
        if period not in {"daily", "weekly", "monthly"}:
            raise ValueError("period must be daily, weekly, or monthly")
        student, tasks, assignments, plan_docs = await self.repository.load(student_id)
        zone_name = student.get("timezone", "Asia/Kolkata")
        zone = ZoneInfo(zone_name)
        now = self.clock().astimezone(timezone.utc)
        today = now.astimezone(zone).date()
        start, end = _period_bounds(period, today)
        start_utc = datetime.combine(start, time.min, zone).astimezone(timezone.utc)
        end_utc = datetime.combine(end + timedelta(days=1), time.min, zone).astimezone(timezone.utc)

        records = [*tasks, *assignments]
        active = [row for row in records if not row.is_deleted]
        pending_tasks = [row for row in active if row.record_type == "task" and row.status != "completed"]
        pending_assignments = [row for row in active if row.record_type == "assignment" and row.status != "completed"]
        overdue_tasks = [row for row in pending_tasks if row.due_date and row.due_date < today]
        overdue_assignments = [row for row in pending_assignments if row.due_date and row.due_date < today]
        completed_in_period = [row for row in active if row.status == "completed" and row.completed_at
                               and start_utc <= row.completed_at < end_utc]
        due_in_period = [row for row in active if row.due_date and start <= row.due_date <= end]
        numerator = sum(1 for row in due_in_period if row.status == "completed" and row.completed_at
                        and row.completed_at < end_utc)
        complete = not any(row.status == "completed" and row.completed_at is None for row in due_in_period)
        denominator = len(due_in_period)
        completion_rate = round(100 * numerator / denominator, 1) if denominator and complete else None

        sessions = _unique_sessions(plan_docs)
        scheduled = [row for row in sessions if (starts := _aware(row.get("starts_at"))) and start <= starts.astimezone(zone).date() <= end]
        completed_period = [row for row in sessions if row.get("state") == "completed" and
                            (completed_at := _aware(row.get("completed_at"))) and start_utc <= completed_at < end_utc]
        planned_minutes = sum(_positive_int(row.get("planned_duration_minutes")) for row in scheduled)
        actual_known = [row for row in completed_period if _positive_or_zero(row.get("actual_completed_minutes")) is not None]
        actual_minutes = sum(_positive_or_zero(row.get("actual_completed_minutes")) for row in actual_known) if actual_known else None
        subjects = sorted({row["subject"] for row in [*scheduled, *completed_period] if isinstance(row.get("subject"), str) and row["subject"]})
        subject_durations = [SubjectProgress(
            subject=subject,
            planned_minutes=sum(_positive_int(row.get("planned_duration_minutes")) for row in scheduled if row.get("subject") == subject),
            actual_logged_minutes=(sum(_positive_or_zero(row.get("actual_completed_minutes")) for row in actual_known if row.get("subject") == subject)
                                   if any(row.get("subject") == subject for row in actual_known) else None),
        ) for subject in subjects]

        activity_dates = sorted({completed_at.astimezone(zone).date() for row in sessions
                                 if row.get("state") == "completed" and
                                 (completed_at := _aware(row.get("completed_at"))) is not None and
                                 completed_at.astimezone(zone).date() <= today})
        active_days = sum(1 for day in activity_dates if start <= day <= end)
        streaks = _streaks(activity_dates, today)
        linked_actual = {}
        for row in completed_period:
            source = row.get("source_record_id")
            minutes = _positive_or_zero(row.get("actual_completed_minutes"))
            if source and minutes is not None:
                linked_actual[source] = linked_actual.get(source, 0) + minutes
        comparisons = [DurationComparison(source_record_id=row.id, title=row.title, subject=row.subject,
                         estimated_minutes=row.estimated_study_minutes,
                         actual_logged_minutes=linked_actual.get(row.id))
                       for row in active if row.estimated_study_minutes is not None and row.id in linked_actual]
        limitations = []
        if denominator == 0:
            limitations.append("No academic records have due dates in this reporting period; completion rate is unavailable.")
        elif not complete:
            limitations.append("At least one completed item has no completion timestamp; completion rate is unavailable.")
        if actual_minutes is None:
            limitations.append("No completed sessions in this period have an explicitly recorded actual duration.")
        if not activity_dates:
            limitations.append("No completed-session history is available to establish a study streak.")
        recommendations = (await self.recommendations.generate(student_id, period=period)
                           if include_recommendations and self.recommendations is not None else [])

        return StudentProgressReport(
            period=period, period_start=start, period_end=end, timezone=zone_name, generated_at=now,
            completed_tasks=sum(row.record_type == "task" for row in completed_in_period),
            completed_assignments=sum(row.record_type == "assignment" for row in completed_in_period),
            pending_tasks=len(pending_tasks), pending_assignments=len(pending_assignments),
            overdue_tasks=len(overdue_tasks), overdue_assignments=len(overdue_assignments),
            completion_rate_numerator=numerator, completion_rate_denominator=denominator,
            completion_rate_percent=completion_rate, completion_rate_data_complete=complete,
            planned_study_minutes=planned_minutes, actual_logged_study_minutes=actual_minutes,
            completed_sessions=sum(row.get("state") == "completed" for row in scheduled),
            skipped_sessions=sum(row.get("state") == "skipped" for row in scheduled),
            subject_durations=subject_durations, consistency_active_days=active_days,
            consistency_days_in_period=(end - start).days + 1,
            consistency_percent=round(100 * active_days / ((end - start).days + 1), 1),
            current_streak_days=streaks[0], longest_streak_days=streaks[1],
            duration_comparisons=comparisons, data_limitations=limitations, recommendations=recommendations,
        )

    async def historical_completion_rate(self, student_id: str, *, days: int = 30):
        """Return due-item completion for fully elapsed local dates only."""
        if not 1 <= days <= 3650:
            raise ValueError("completion observation window is invalid")
        student, tasks, assignments, _plans = await self.repository.load(student_id)
        zone = ZoneInfo(student.get("timezone", "Asia/Kolkata"))
        today = self.clock().astimezone(zone).date()
        start = today - timedelta(days=days)
        rows = [row for row in [*tasks, *assignments] if not row.is_deleted and row.due_date
                and start <= row.due_date < today]
        denominator = len(rows)
        if denominator == 0 or any(row.status == "completed" and row.completed_at is None for row in rows):
            return None
        end_utc = datetime.combine(today, time.min, zone).astimezone(timezone.utc)
        numerator = sum(1 for row in rows if row.status == "completed" and row.completed_at and row.completed_at < end_utc)
        return {"numerator": numerator, "denominator": denominator,
                "percent": round(100 * numerator / denominator, 1)}


def _period_bounds(period: str, today: date):
    if period == "daily":
        return today, today
    if period == "weekly":
        start = today - timedelta(days=today.weekday())
        return start, today
    start = today.replace(day=1)
    return start, today


def _unique_sessions(documents):
    found = {}
    for doc in documents:
        current = doc.get("current", {}) or {}
        for row in current.get("sessions", []):
            if row.get("session_id"):
                found[row["session_id"]] = row
        for historical in doc.get("history", []):
            for row in historical.get("sessions", []):
                if row.get("session_id"):
                    found.setdefault(row["session_id"], row)
    return list(found.values())


def _aware(value):
    if isinstance(value, str):
        try:
            value = datetime.fromisoformat(value.replace("Z", "+00:00"))
        except ValueError:
            return None
    if not isinstance(value, datetime):
        return None
    if value.tzinfo is None or value.utcoffset() is None:
        return None
    return value.astimezone(timezone.utc)


def _positive_int(value):
    return value if isinstance(value, int) and not isinstance(value, bool) and value > 0 else 0


def _positive_or_zero(value):
    return value if isinstance(value, int) and not isinstance(value, bool) and value >= 0 else None


def _streaks(active_dates: list[date], today: date) -> tuple[int, int]:
    if not active_dates:
        return 0, 0
    longest = current = run = 0
    previous = None
    for day in active_dates:
        run = run + 1 if previous and day == previous + timedelta(days=1) else 1
        longest = max(longest, run)
        previous = day
    current = 0
    cursor = today
    date_set = set(active_dates)
    while cursor in date_set:
        current += 1
        cursor -= timedelta(days=1)
    return current, longest
