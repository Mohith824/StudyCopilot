"""Deterministic daily briefing and weekly reporting plus scheduler integration."""

from datetime import date, datetime, time, timedelta, timezone
import hashlib
import json
from uuid import uuid4
from zoneinfo import ZoneInfo

from bson import ObjectId

from app.schemas.academic_summary import (
    AcademicSummaryPreferences,
    AcademicPriority,
    AcademicSummaryRecord,
    BriefingSession,
    DailyAcademicBriefing,
    SummaryAcademicItem,
    SubjectStudyDuration,
    WeeklyAcademicSummary,
)
from app.services.phone_normalization import normalize_phone
from app.services.reminder_service import _within_notification_hours


class AcademicSummaryService:
    def __init__(self, students, academics, exams, plans, planner, summaries, reminder_preferences,
                 scheduler_jobs, *, config, recommendations=None, clock=None):
        self.students = students
        self.academics = academics
        self.exams = exams
        self.plans = plans
        self.planner = planner
        self.summaries = summaries
        self.reminder_preferences = reminder_preferences
        self.scheduler_jobs = scheduler_jobs
        self.config = config
        self.recommendations = recommendations
        self.clock = clock or (lambda: datetime.now(timezone.utc))

    async def daily_briefing(self, student_id: str, local_day: date | None = None) -> DailyAcademicBriefing:
        student = await self._student(student_id)
        context = await self.planner.context_provider.get_context(student_id)
        zone = ZoneInfo(context.timezone)
        now = self.clock().astimezone(timezone.utc)
        day = local_day or now.astimezone(zone).date()
        items = await self._academic_items(student_id)
        tasks = [item for item in items if item.kind in {"task", "assignment"}]
        active_tasks = [item for item in tasks if item.status in {"pending", "in_progress"}]
        today = [item for item in active_tasks if item.due_date == day]
        overdue = [item for item in tasks if item.due_date < day and item.status in {"pending", "in_progress"}]
        approaching = [item for item in active_tasks if day < item.due_date <= day + timedelta(days=7)]
        exams = [item for item in items if item.kind == "exam" and day <= item.due_date <= day + timedelta(days=7)]

        plan_docs = await self.plans.list_for_student(student_id)
        sessions = self._sessions_on(plan_docs, day, zone)
        confirmed_daily = await self.plans.get(student_id, "daily", day)
        proposed = []
        daily_minutes = context.study_preferences.daily_study_minutes
        if not confirmed_daily and daily_minutes and daily_minutes > 0 and context.subjects:
            preview = await self.planner.preview(
                student_id, period="daily", start_date=day, available_minutes=daily_minutes,
                subjects=context.subjects,
                preferences={"study_start": context.study_preferences.study_start,
                             "study_end": context.study_preferences.study_end},
            )
            proposed = preview.plan.sessions

        priorities = [AcademicPriority.model_validate(row) for row in
                      (await self.planner.ranked_priorities(student_id, day))[:5]]
        recommendations = (await self.recommendations.generate(student_id, period="daily")
                           if self.recommendations is not None else [])
        briefing = DailyAcademicBriefing(
            student_id=student_id, local_date=day, timezone=context.timezone, generated_at=now,
            confirmed_daily_plan_exists=confirmed_daily is not None, due_today=today,
            approaching_deadlines=approaching, overdue_work=overdue, upcoming_exams=exams,
            sessions_today=sessions, proposed_sessions=proposed, priorities=priorities,
            recommendations=recommendations,
            content="Pending summary formatting", source_digest="0" * 64,
        )
        content = format_daily_briefing(briefing)
        digest = _daily_source_digest(briefing)
        return briefing.model_copy(update={"content": content, "source_digest": digest})

    async def weekly_summary(self, student_id: str, period_start: date | None = None) -> WeeklyAcademicSummary:
        student = await self._student(student_id)
        zone = ZoneInfo(student.get("timezone", "Asia/Kolkata"))
        now = self.clock().astimezone(timezone.utc)
        local_today = now.astimezone(zone).date()
        monday = local_today - timedelta(days=local_today.weekday())
        start = period_start or monday - timedelta(days=7)
        if start.weekday() != 0:
            raise ValueError("weekly summary period must start on Monday in the student's timezone")
        end = start + timedelta(days=6)
        start_utc = datetime.combine(start, time.min, zone).astimezone(timezone.utc)
        end_utc = datetime.combine(end + timedelta(days=1), time.min, zone).astimezone(timezone.utc)

        records = await self._academic_items(student_id)
        task_records = [item for item in records if item.kind in {"task", "assignment"}]
        raw_records = await self._all_academic_responses(student_id)
        completed_period = [row for row in raw_records if row.status == "completed" and row.completed_at
                            and start_utc <= row.completed_at < end_utc]
        pending_tasks = [item for item in task_records if item.kind == "task" and item.status in {"pending", "in_progress"}]
        pending_assignments = [item for item in task_records if item.kind == "assignment" and item.status in {"pending", "in_progress"}]
        overdue_tasks = [item for item in pending_tasks if item.due_date < local_today]
        overdue_assignments = [item for item in pending_assignments if item.due_date < local_today]
        due_period = [row for row in raw_records if row.due_date and start <= row.due_date <= end]
        numerator = sum(1 for row in due_period if row.status == "completed" and row.completed_at and row.completed_at < end_utc)
        rate_known = not any(row.status == "completed" and row.completed_at is None for row in due_period)
        denominator = len(due_period)
        rate = round(100 * numerator / denominator, 1) if denominator and rate_known else None

        plan_docs = await self.plans.list_for_student(student_id)
        scheduled_sessions = []
        completed_in_period = []
        for doc in plan_docs:
            for session in _plan_sessions(doc):
                starts = _as_aware(session.get("starts_at"))
                if starts is not None and start <= starts.astimezone(zone).date() <= end:
                    scheduled_sessions.append(session)
                completed_at = _as_aware(session.get("completed_at"))
                if session.get("state") == "completed" and completed_at and start_utc <= completed_at < end_utc:
                    completed_in_period.append(session)
        planned_minutes = sum(int(row.get("planned_duration_minutes", 0)) for row in scheduled_sessions)
        missing_actual = sum(1 for row in completed_in_period if row.get("actual_completed_minutes") is None)
        missing_completion_timestamp = sum(1 for row in scheduled_sessions
            if row.get("state") == "completed" and _as_aware(row.get("completed_at")) is None)
        known_actual = [row for row in completed_in_period if row.get("actual_completed_minutes") is not None]
        actual_minutes = sum(int(row["actual_completed_minutes"]) for row in known_actual) if known_actual else None
        subjects = sorted({row.get("subject") for row in [*scheduled_sessions, *completed_in_period] if row.get("subject")})
        subject_durations = [SubjectStudyDuration(
            subject=subject,
            planned_minutes=sum(int(row.get("planned_duration_minutes", 0)) for row in scheduled_sessions if row.get("subject") == subject),
            actual_logged_minutes=(sum(int(row["actual_completed_minutes"]) for row in known_actual if row.get("subject") == subject)
                                   if any(row.get("subject") == subject for row in known_actual) else None),
        ) for subject in subjects]

        upcoming_from = local_today
        upcoming_to = local_today + timedelta(days=7)
        upcoming_deadlines = [item for item in task_records if item.status in {"pending", "in_progress"}
                              and item.due_date and upcoming_from <= item.due_date <= upcoming_to]
        upcoming_exams = [item for item in records if item.kind == "exam"
                          and upcoming_from <= item.due_date <= upcoming_to]
        priorities = [AcademicPriority.model_validate(row) for row in
                      (await self.planner.ranked_priorities(student_id, local_today))[:5]]
        recommendations = (await self.recommendations.generate(student_id, period="weekly")
                           if self.recommendations is not None else [])
        summary = WeeklyAcademicSummary(
            student_id=student_id, period_start=start, period_end=end, timezone=str(zone), generated_at=now,
            tasks_completed_during_period=sum(1 for row in completed_period if row.record_type == "task"),
            assignments_completed_during_period=sum(1 for row in completed_period if row.record_type == "assignment"),
            pending_tasks_now=len(pending_tasks), overdue_tasks_now=len(overdue_tasks),
            pending_assignments_now=len(pending_assignments), overdue_assignments_now=len(overdue_assignments),
            planned_study_minutes=planned_minutes, actual_logged_study_minutes=actual_minutes,
            completed_sessions_scheduled_in_period=sum(1 for row in scheduled_sessions if row.get("state") == "completed"),
            skipped_sessions_scheduled_in_period=sum(1 for row in scheduled_sessions if row.get("state") == "skipped"),
            sessions_missing_completion_timestamp=missing_completion_timestamp,
            sessions_missing_actual_duration=missing_actual, subject_durations=subject_durations,
            completion_rate_numerator=numerator, completion_rate_denominator=denominator,
            completion_rate_percent=rate, completion_rate_data_complete=rate_known,
            upcoming_deadlines=upcoming_deadlines, upcoming_exams=upcoming_exams,
            priorities=priorities, recommendations=recommendations,
            content="Pending summary formatting", source_digest="0" * 64,
        )
        content = format_weekly_summary(summary)
        digest = _summary_source_digest(summary)
        return summary.model_copy(update={"content": content, "source_digest": digest})

    async def set_preferences(self, student_id: str, preferences: AcademicSummaryPreferences):
        await self._student(student_id)
        if preferences.student_id != student_id:
            raise ValueError("summary preference owner mismatch")
        values = preferences.model_dump(exclude={"student_id", "updated_at", "preferred_start", "preferred_end",
                                                  "quiet_start", "quiet_end"}, mode="python")
        saved = await self.reminder_preferences.set_preferences(student_id, values)
        return self._summary_preferences_from(saved, student_id)

    async def reconcile_student(self, student_id: str):
        student = await self._student(student_id)
        prefs = await self._preferences(student)
        zone = ZoneInfo(prefs.timezone)
        now = self.clock().astimezone(timezone.utc)
        local_today = now.astimezone(zone).date()
        if prefs.daily_briefing_enabled:
            due = datetime.combine(local_today, prefs.daily_briefing_local_time, zone).astimezone(timezone.utc)
            due = _within_notification_hours(due, zone, prefs)
            await self.scheduler_jobs.cancel_summary_jobs(student_id, "daily_briefing",
                keep_period_start=local_today.isoformat(), now=now)
            await self._schedule(student_id, "daily_briefing", local_today, due, now)
        if prefs.weekly_summary_enabled:
            days_ahead = (prefs.weekly_summary_day - local_today.weekday()) % 7
            target = local_today + timedelta(days=days_ahead)
            due = datetime.combine(target, prefs.weekly_summary_local_time, zone).astimezone(timezone.utc)
            due = _within_notification_hours(due, zone, prefs)
            if target == local_today and now > due and now - due > timedelta(minutes=self.config.academic_summary_catchup_window_minutes):
                target += timedelta(days=7)
                due = datetime.combine(target, prefs.weekly_summary_local_time, zone).astimezone(timezone.utc)
                due = _within_notification_hours(due, zone, prefs)
            report_start = target - timedelta(days=7)
            await self.scheduler_jobs.cancel_summary_jobs(student_id, "weekly_summary",
                keep_period_start=report_start.isoformat(), now=now)
            await self._schedule(student_id, "weekly_summary", report_start, due, now)

    async def dispatch_job(self, job, scheduler_jobs, outbox, identity_links, recipient_preferences):
        student_id = str(job["student_id"])
        summary_type = job.get("summary_type", job.get("job_type"))
        period_start = date.fromisoformat(job["period_start"])
        student = await self._student(student_id)
        report = (await self.daily_briefing(student_id, period_start) if summary_type == "daily_briefing"
                  else await self.weekly_summary(student_id, period_start))
        now = self.clock().astimezone(timezone.utc)
        doc = {"summary_id": f"sum_{uuid4().hex}", "student_id": ObjectId(student_id),
               "summary_type": summary_type, "period_start": report.local_date.isoformat() if summary_type == "daily_briefing" else report.period_start.isoformat(),
               "period_end": report.local_date.isoformat() if summary_type == "daily_briefing" else report.period_end.isoformat(),
               "status": "generated", "source_digest": report.source_digest, "content": report.content,
               "snapshot": report.model_dump(mode="json"), "suppression_reason": None,
               "created_at": now, "updated_at": now}
        saved, created = await self.summaries.create_once(doc)
        record = AcademicSummaryRecord.model_validate(saved)
        if not created and record.status in {"suppressed", "accepted", "delivered", "failed", "expired"}:
            await scheduler_jobs.complete(job["job_id"], job["claim_token"], now=now)
            return record.status
        due_at = _as_aware(job.get("due_at"))
        if due_at is not None and now - due_at > timedelta(minutes=self.config.academic_summary_catchup_window_minutes):
            await self.summaries.set_status(student_id, record.summary_id, "expired", "summary_catchup_window_expired")
            await scheduler_jobs.complete(job["job_id"], job["claim_token"], now=now)
            return "expired"
        prefs = await self._preferences(student)
        enabled = prefs.daily_briefing_enabled if summary_type == "daily_briefing" else prefs.weekly_summary_enabled
        reason = None
        if not enabled:
            reason = "summary_preference_disabled"
        elif not self._job_matches_preferences(summary_type, period_start, job.get("due_at"), prefs, ZoneInfo(prefs.timezone)):
            reason = "summary_preference_changed"
        elif not self.config.live_outgoing_configuration_ready():
            reason = "live_delivery_disabled_or_incomplete"
        elif not student.get("phone_number"):
            reason = "recipient_phone_unavailable"
        else:
            links = await identity_links.find_by_student_and_scope(student_id, self.config.whatsapp_business_account_id or "",
                self.config.whatsapp_phone_number_id or "", active_only=True)
            if not any(link.get("normalized_sender_phone_number")
                       and normalize_phone(link["normalized_sender_phone_number"]) == normalize_phone(student["phone_number"])
                       for link in links):
                reason = "verified_identity_required"
            elif await recipient_preferences.is_opted_out(self.config.whatsapp_business_account_id or "",
                    self.config.whatsapp_phone_number_id or "", student["phone_number"]):
                reason = "recipient_opted_out"
        if reason:
            await self.summaries.set_status(student_id, record.summary_id, "suppressed", reason)
            await scheduler_jobs.complete(job["job_id"], job["claim_token"], now=now)
            return "suppressed"
        template = (self.config.daily_briefing_template_name if summary_type == "daily_briefing"
                    else self.config.weekly_summary_template_name).strip()
        if not template:
            await self.summaries.set_status(student_id, record.summary_id, "suppressed", "approved_template_unavailable")
            await scheduler_jobs.complete(job["job_id"], job["claim_token"], now=now)
            return "suppressed"
        # Mark provenance eligible before inserting the outbox row. A retry can
        # repeat the unique insert if the process stops between these writes.
        await self.summaries.set_status(student_id, record.summary_id, "queued")
        if not await self.is_current(student_id, record.summary_id):
            await self.summaries.set_status(student_id, record.summary_id, "suppressed", "academic_records_changed")
            await scheduler_jobs.complete(job["job_id"], job["claim_token"], now=now)
            return "suppressed"
        queued = await outbox.queue_scheduled_summary(record, student, template,
            self.config.academic_summary_template_language, self.config.whatsapp_business_account_id or "",
            self.config.whatsapp_phone_number_id or "")
        if queued:
            await self.summaries.set_status(student_id, record.summary_id, "queued")
            await scheduler_jobs.complete(job["job_id"], job["claim_token"], now=now)
            return "queued"
        # A duplicate outbox event is an idempotent prior acceptance of this queue operation.
        await self.summaries.set_status(student_id, record.summary_id, "queued")
        await scheduler_jobs.complete(job["job_id"], job["claim_token"], now=now)
        return "queued"

    async def is_current(self, student_id: str, summary_id: str) -> bool:
        saved = await self.summaries.get(student_id, summary_id)
        if saved is None or saved.get("status") != "queued":
            return False
        kind = saved["summary_type"]
        start = date.fromisoformat(saved["period_start"])
        current = await self.daily_briefing(student_id, start) if kind == "daily_briefing" else await self.weekly_summary(student_id, start)
        return current.source_digest == saved.get("source_digest")

    async def _schedule(self, student_id, summary_type, report_start, due_at, now):
        owner = hashlib.sha256(student_id.encode()).hexdigest()[:24]
        period = report_start.isoformat()
        key = f"{summary_type}:{owner}:{period}"
        job_id = f"sumjob_{hashlib.sha256(key.encode()).hexdigest()[:32]}"
        await self.scheduler_jobs.upsert_summary(job_id=job_id, job_key=key, student_id=student_id,
            summary_type=summary_type, period_start=period, due_at=due_at, now=now)

    @staticmethod
    def _job_matches_preferences(summary_type, period_start, due_at, preferences, zone):
        due_at = _as_aware(due_at)
        if due_at is None:
            return False
        if summary_type == "daily_briefing":
            target = period_start
            clock = preferences.daily_briefing_local_time
        else:
            target = period_start + timedelta(days=7)
            if target.weekday() != preferences.weekly_summary_day:
                return False
            clock = preferences.weekly_summary_local_time
        expected = datetime.combine(target, clock, zone).astimezone(timezone.utc)
        expected = _within_notification_hours(expected, zone, preferences)
        return due_at == expected

    async def _student(self, student_id):
        if not ObjectId.is_valid(student_id):
            raise ValueError("student identity is invalid")
        student = await self.students.get_student_by_id(ObjectId(student_id))
        if student is None:
            raise ValueError("student identity could not be authorized")
        return student

    async def _preferences(self, student):
        saved = await self.reminder_preferences.get_preferences(str(student["_id"]))
        if saved:
            return self._summary_preferences_from(saved, str(student["_id"]))
        return AcademicSummaryPreferences(student_id=str(student["_id"]), timezone=student.get("timezone", "Asia/Kolkata"),
                                          updated_at=self.clock())

    @staticmethod
    def _summary_preferences_from(saved, student_id):
        names = AcademicSummaryPreferences.model_fields
        payload = {key: saved[key] for key in names if key in saved}
        payload["student_id"] = student_id
        return AcademicSummaryPreferences.model_validate(payload)

    async def _all_academic_responses(self, student_id):
        tasks = await self.academics.list(student_id, "task", status="all", limit=500)
        assignments = await self.academics.list(student_id, "assignment", status="all", limit=500)
        return [*tasks, *assignments]

    async def _academic_items(self, student_id):
        rows = await self._all_academic_responses(student_id)
        exams = await self.exams.list(student_id, period="all", limit=500)
        items = [SummaryAcademicItem(source_id=row.id, kind=row.record_type, title=row.title,
            subject=row.subject, due_date=row.due_date, due_time=row.due_time, status=row.status)
            for row in rows if not row.is_deleted and row.due_date]
        items.extend(SummaryAcademicItem(source_id=row.id, kind="exam", title=row.title, subject=row.subject,
            due_date=row.exam_date, due_time=row.exam_time, status=row.preparation_status)
            for row in exams if not row.is_deleted)
        return items

    @staticmethod
    def _sessions_on(plan_docs, local_day, zone):
        found = {}
        for doc in plan_docs:
            for session in _plan_sessions(doc):
                start = _as_aware(session.get("starts_at"))
                if start is None or start.astimezone(zone).date() != local_day:
                    continue
                found[session["session_id"]] = BriefingSession(session_id=session["session_id"],
                    title=session["source_title"], subject=session["subject"], starts_at=start,
                    planned_minutes=session["planned_duration_minutes"], state=session["state"])
        return sorted(found.values(), key=lambda session: (session.starts_at, session.session_id))


def format_daily_briefing(report: DailyAcademicBriefing) -> str:
    lines = [f"StudyPilot daily briefing — {report.local_date.isoformat()}"]
    if report.due_today:
        lines.append("Due today: " + "; ".join(_brief_item(item) for item in report.due_today[:8]))
    if report.overdue_work:
        lines.append("Overdue: " + "; ".join(_brief_item(item) for item in report.overdue_work[:8]))
    if report.approaching_deadlines:
        lines.append("Coming up: " + "; ".join(_brief_item(item) for item in report.approaching_deadlines[:8]))
    if report.upcoming_exams:
        lines.append("Exams: " + "; ".join(_brief_item(item) for item in report.upcoming_exams[:5]))
    if report.sessions_today:
        lines.append("Study sessions: " + "; ".join(f"{s.starts_at.astimezone(ZoneInfo(report.timezone)).strftime('%H:%M')} {s.subject} ({s.planned_minutes} min, {s.state})" for s in report.sessions_today[:8]))
    if report.proposed_sessions:
        lines.append("Proposed schedule (not saved): " + "; ".join(
            f"{s.starts_at.astimezone(ZoneInfo(report.timezone)).strftime('%H:%M')} {s.subject} ({s.planned_duration_minutes} min estimated)"
            for s in report.proposed_sessions[:8]))
    if report.priorities:
        lines.append("Priority: " + "; ".join(f"{p.title} — {p.explanation}" for p in report.priorities[:3]))
    if report.recommendations:
        lines.append("Recommendations (suggestions only): " + "; ".join(
            item.suggested_action for item in report.recommendations[:3]))
    if len(lines) == 1:
        lines.append("No academic commitments are due or scheduled today. Enjoy the clear time, or review a subject when convenient.")
    return "\n".join(lines)[:3500]


def format_weekly_summary(report: WeeklyAcademicSummary) -> str:
    lines = [f"StudyPilot weekly summary — {report.period_start.isoformat()} to {report.period_end.isoformat()}",
             f"Completed this week: {report.tasks_completed_during_period} tasks, {report.assignments_completed_during_period} assignments.",
             f"Tasks now: {report.pending_tasks_now} pending, {report.overdue_tasks_now} overdue; assignments: "
             f"{report.pending_assignments_now} pending, {report.overdue_assignments_now} overdue.",
             f"Planned study time (sessions scheduled this week): {report.planned_study_minutes} minutes."]
    lines.append("Actual logged study time (sessions completed this week): " +
                 (f"{report.actual_logged_study_minutes} minutes." if report.actual_logged_study_minutes is not None else "not enough data."))
    lines.append(f"Sessions scheduled this week: {report.completed_sessions_scheduled_in_period} completed, "
                 f"{report.skipped_sessions_scheduled_in_period} skipped.")
    if report.sessions_missing_actual_duration:
        lines.append(f"Actual duration is missing for {report.sessions_missing_actual_duration} completed session(s).")
    if report.sessions_missing_completion_timestamp:
        lines.append(f"Completion date is missing for {report.sessions_missing_completion_timestamp} older completed session(s).")
    if report.completion_rate_percent is None:
        lines.append("Completion rate: not enough data.")
    else:
        lines.append(f"Completion rate for items due this week: {report.completion_rate_numerator}/{report.completion_rate_denominator} ({report.completion_rate_percent:.1f}%).")
    if report.subject_durations:
        lines.append("By subject: " + "; ".join(f"{s.subject}: {s.planned_minutes} planned min, " +
            (f"{s.actual_logged_minutes} logged min" if s.actual_logged_minutes is not None else "logged time not available")
            for s in report.subject_durations[:8]))
    if report.upcoming_deadlines:
        lines.append("Upcoming deadlines: " + "; ".join(_brief_item(x) for x in report.upcoming_deadlines[:6]))
    if report.upcoming_exams:
        lines.append("Upcoming exams: " + "; ".join(_brief_item(x) for x in report.upcoming_exams[:6]))
    if report.priorities:
        lines.append("Suggested next steps: " + "; ".join(f"{p.title} — {p.explanation}" for p in report.priorities[:3]))
    if report.recommendations:
        lines.append("Recommendations (not confirmed actions): " + "; ".join(
            item.suggested_action for item in report.recommendations[:3]))
    if report.tasks_completed_during_period == 0 and report.assignments_completed_during_period == 0 and report.planned_study_minutes == 0 and not report.upcoming_deadlines and not report.upcoming_exams:
        lines.append("There were no recorded academic activities or upcoming deadlines in this summary.")
    return "\n".join(lines)[:3500]


def _brief_item(item):
    due = item.due_date.isoformat() + (f" {item.due_time.isoformat(timespec='minutes')}" if item.due_time else "")
    return f"{item.title} ({item.subject or 'subject not set'}, {due})"


def _as_aware(value):
    if isinstance(value, str):
        try:
            value = datetime.fromisoformat(value.replace("Z", "+00:00"))
        except ValueError:
            return None
    if not isinstance(value, datetime):
        return None
    if value.tzinfo is None or value.utcoffset() is None:
        return value.replace(tzinfo=timezone.utc)
    return value.astimezone(timezone.utc)


def _plan_sessions(document):
    """Read current and historical versions, preferring current state for duplicate IDs."""
    found = {}
    current = document.get("current", {})
    for session in current.get("sessions", []):
        if session.get("session_id"):
            found[session["session_id"]] = session
    for snapshot in reversed(document.get("history", [])):
        for session in snapshot.get("sessions", []):
            if session.get("session_id"):
                found.setdefault(session["session_id"], session)
    return list(found.values())


def _digest(value):
    raw = json.dumps(value, sort_keys=True, separators=(",", ":"), ensure_ascii=False)
    return hashlib.sha256(raw.encode()).hexdigest()


def _daily_source_digest(report: DailyAcademicBriefing) -> str:
    payload = report.model_dump(mode="json", exclude={"generated_at", "content", "source_digest"})
    # Preview session IDs are deliberately fresh because a proposed plan is
    # never persisted. Hash its validated schedule values, not those IDs.
    for proposed in payload.get("proposed_sessions", []):
        proposed.pop("session_id", None)
    _remove_recommendation_timestamps(payload)
    return _digest(payload)


def _summary_source_digest(report: WeeklyAcademicSummary) -> str:
    payload = report.model_dump(mode="json", exclude={"generated_at", "content", "source_digest"})
    _remove_recommendation_timestamps(payload)
    return _digest(payload)


def _remove_recommendation_timestamps(payload):
    for recommendation in payload.get("recommendations", []):
        recommendation.pop("generated_at", None)
