"""Deterministic reminder generation, ownership, and notification policy."""

from datetime import date, datetime, time, timedelta, timezone
import hashlib
from uuid import uuid4
from zoneinfo import ZoneInfo

from bson import ObjectId

from app.schemas.ai_agent import ReminderRecord, ReminderToolOutput
from app.schemas.reminder import ReminderPreferences, StoredReminder
from app.services.phone_normalization import normalize_phone


class ReminderService:
    def __init__(self, reminders, students, academics, exams, plans=None, scheduler_jobs=None, *, config, clock=None):
        self.reminders = reminders
        self.students = students
        self.academics = academics
        self.exams = exams
        self.plans = plans
        self.scheduler_jobs = scheduler_jobs
        self.config = config
        self.clock = clock or (lambda: datetime.now(timezone.utc))

    async def set_custom(self, student_id: str, title: str, remind_at: datetime, operation_id: str) -> StoredReminder:
        student = await self._student(student_id)
        if remind_at.tzinfo is None or remind_at.utcoffset() is None:
            raise ValueError("custom reminder time must be timezone-aware")
        now = self.clock().astimezone(timezone.utc)
        at = remind_at.astimezone(timezone.utc)
        if at <= now:
            raise ValueError("custom reminder time must be in the future")
        key = _key(f"custom|{student_id}|{operation_id}")
        doc = self._document(student, key, "custom", None, title, f"Reminder: {title}", at, at, now, source_type="custom")
        saved, _ = await self.reminders.upsert(doc)
        if self.scheduler_jobs is not None and saved.get("status") == "scheduled":
            await self.scheduler_jobs.upsert_reminder(job_id=f"job_{saved['reminder_id']}_{int(at.timestamp())}",
                job_key=f"reminder:{key}:{int(at.timestamp())}", reminder_id=saved["reminder_id"],
                student_id=student_id, due_at=at, now=now, allow_reactivate=True)
        return StoredReminder.model_validate(saved)

    async def update_custom(self, student_id: str, reminder_id: str, remind_at: datetime, operation_id: str):
        if remind_at.tzinfo is None or remind_at.utcoffset() is None or remind_at <= self.clock():
            raise ValueError("custom reminder requires a future timezone-aware time")
        result = await self.reminders.update_custom(
            student_id, reminder_id, changes={"remind_at": remind_at.astimezone(timezone.utc), "status": "scheduled",
                                              "suppression_reason": None}, operation_id=operation_id,
        )
        if result is None:
            raise ValueError("custom reminder was not found or is no longer editable")
        if self.scheduler_jobs is not None:
            await self.scheduler_jobs.upsert_reminder(
                job_id=f"job_{reminder_id}_{int(remind_at.timestamp())}",
                job_key=f"reminder:{reminder_id}:{int(remind_at.timestamp())}", reminder_id=reminder_id,
                student_id=student_id, due_at=remind_at.astimezone(timezone.utc),
                now=self.clock().astimezone(timezone.utc), allow_reactivate=True,
            )
        return StoredReminder.model_validate(result)

    async def cancel_custom(self, student_id: str, reminder_id: str, operation_id: str):
        result = await self.reminders.cancel(student_id, reminder_id, operation_id)
        if result is None:
            raise ValueError("custom reminder was not found or is no longer cancellable")
        return StoredReminder.model_validate(result)

    async def view(self, student_id: str, status: str = "upcoming") -> ReminderToolOutput:
        docs = await self.reminders.list_for_student(student_id, status)
        items = [ReminderRecord(reference=d["reminder_id"], title=d["title"], remind_at=d["remind_at"],
                                status="completed" if d["status"] == "delivered" else
                                "cancelled" if d["status"] in {"cancelled", "suppressed", "expired", "failed"} else "upcoming")
                 for d in docs]
        return ReminderToolOutput(status="success", message=f"Found {len(items)} reminder(s).", items=items)

    async def set_preferences(self, student_id: str, preferences: ReminderPreferences):
        if preferences.student_id != student_id:
            raise ValueError("reminder preference owner mismatch")
        values = preferences.model_dump(exclude={"student_id", "updated_at"}, mode="python")
        saved = await self.reminders.set_preferences(student_id, values)
        if preferences.opted_in and self.scheduler_jobs is not None:
            now = self.clock().astimezone(timezone.utc)
            for reminder in await self.reminders.reactivate_preference_suppressed(student_id, now=now):
                due = reminder["remind_at"]
                if reminder.get("reminder_type") == "custom":
                    job_id = f"job_{reminder['reminder_id']}_{int(due.timestamp())}"
                    job_key = f"reminder:{reminder['reminder_id']}:{int(due.timestamp())}"
                else:
                    job_id = f"job_{reminder['reminder_id']}"
                    job_key = f"reminder:{reminder['event_key']}"
                await self.scheduler_jobs.upsert_reminder(job_id=job_id, job_key=job_key,
                    reminder_id=reminder["reminder_id"], student_id=student_id, due_at=due, now=now,
                    allow_reactivate=True)
        return ReminderPreferences.model_validate({**saved, "student_id": student_id})

    async def reconcile_student(self, student_id: str, scheduler_jobs):
        student = await self._student(student_id)
        preferences = await self._preferences(student)
        zone = ZoneInfo(preferences.timezone)
        now = self.clock().astimezone(timezone.utc)
        events = []
        tasks = await self.academics.list(student_id, "task", status="open", limit=200)
        assignments = await self.academics.list(student_id, "assignment", status="open", limit=200)
        for record in [*tasks, *assignments]:
            if not record.due_date:
                continue
            kind = "assignment" if record.record_type == "assignment" else "overdue_work" if record.due_date < now.astimezone(zone).date() else "assignment"
            if kind == "overdue_work":
                due = self._date_only_at(record.due_date + timedelta(days=1), zone, preferences)
                events.append((kind, record.id, record.title, f"This academic item is overdue: {record.title}.", due, None, record.record_type, record.due_date, record.due_time))
            else:
                due = self._reminder_time(record.due_date, record.due_time, self.config.reminder_assignment_lead_minutes, zone, preferences)
                events.append(("assignment", record.id, record.title, f"Upcoming deadline: {record.title}.", due, _event_datetime(record.due_date, record.due_time, zone), record.record_type, record.due_date, record.due_time))
        exam_leads = _lead_minutes(self.config.reminder_exam_lead_minutes)
        for exam in await self.exams.list(student_id, period="upcoming", limit=200):
            if exam.preparation_status == "ready":
                continue
            for lead in exam_leads:
                due = self._reminder_time(exam.exam_date, exam.exam_time, lead, zone, preferences)
                events.append(("exam", exam.id, exam.title, f"Upcoming exam: {exam.title} ({exam.subject}).", due,
                               _event_datetime(exam.exam_date, exam.exam_time, zone), "exam", exam.exam_date, exam.exam_time))
        if self.plans is not None:
            docs = await self.plans.list_for_student(student_id)
            for plan_doc in docs:
                for session in plan_doc.get("current", {}).get("sessions", []):
                    if session.get("state") != "pending":
                        continue
                    start = _parse_datetime(session.get("starts_at"))
                    if start is None:
                        continue
                    due = start - timedelta(minutes=self.config.reminder_study_session_lead_minutes)
                    events.append(("study_session", session["session_id"], session["source_title"],
                                   f"Study session coming up: {session['source_title']} ({session['subject']}).", due, start, "study_session", start.date(), start.time()))
        event_keys = set()
        for kind, source_id, title, content, due, event_at, source_type, source_due_date, source_due_time in events:
            event_key = _key(f"{student_id}|{kind}|{source_id}|{int(due.timestamp())}")
            event_keys.add(event_key)
            doc = self._document(student, event_key, kind, source_id, title, content, due, event_at, now,
                                 source_type=source_type, source_due_date=source_due_date, source_due_time=source_due_time)
            saved, _ = await self.reminders.upsert(doc)
            if saved.get("status") == "scheduled":
                await scheduler_jobs.upsert_reminder(
                    job_id=f"job_{saved['reminder_id']}", job_key=f"reminder:{event_key}",
                    reminder_id=saved["reminder_id"], student_id=student_id, due_at=due, now=now,
                )
        await self.reminders.cancel_obsolete_generated(student_id, event_keys, now=now)
        return len(events)

    async def dispatch_due_job(self, job, scheduler_jobs, outbox, identity_links, recipient_preferences):
        now = self.clock().astimezone(timezone.utc)
        reminder = await self.reminders.get(str(job["student_id"]), job["reminder_id"])
        if not reminder or reminder.get("status") in {"cancelled", "expired", "accepted", "delivered"}:
            await scheduler_jobs.complete(job["job_id"], job["claim_token"], now=now)
            return "obsolete"
        if reminder["remind_at"] > now:
            await scheduler_jobs.complete(job["job_id"], job["claim_token"], now=now)
            return "rescheduled"
        if not await self._source_is_current(str(job["student_id"]), reminder):
            await self.reminders.set_status(reminder["reminder_id"], "cancelled", "source_record_changed_or_removed")
            await scheduler_jobs.complete(job["job_id"], job["claim_token"], now=now)
            return "obsolete"
        if now - reminder["remind_at"] > timedelta(minutes=self.config.reminder_catchup_window_minutes):
            await self.reminders.set_status(reminder["reminder_id"], "expired", "catchup_window_expired")
            await scheduler_jobs.complete(job["job_id"], job["claim_token"], now=now)
            return "expired"
        student = await self._student(str(job["student_id"]))
        prefs = await self._preferences(student)
        if not prefs.opted_in or reminder["reminder_type"] not in prefs.reminder_types:
            await self.reminders.set_status(reminder["reminder_id"], "suppressed", "reminders_not_enabled")
            await scheduler_jobs.complete(job["job_id"], job["claim_token"], now=now)
            return "suppressed"
        if not self._within_preferred_window(now, prefs):
            await self.reminders.set_status(reminder["reminder_id"], "suppressed", "outside_preferred_notification_hours")
            await scheduler_jobs.complete(job["job_id"], job["claim_token"], now=now)
            return "suppressed"
        phone = student.get("phone_number")
        if not phone:
            await self.reminders.set_status(reminder["reminder_id"], "suppressed", "recipient_phone_unavailable")
            await scheduler_jobs.complete(job["job_id"], job["claim_token"], now=now)
            return "suppressed"
        links = await identity_links.find_by_student_and_scope(
            str(job["student_id"]), self.config.whatsapp_business_account_id or "",
            self.config.whatsapp_phone_number_id or "", active_only=True,
        )
        if not any(link.get("normalized_sender_phone_number")
                   and normalize_phone(link["normalized_sender_phone_number"]) == normalize_phone(phone)
                   for link in links):
            await self.reminders.set_status(reminder["reminder_id"], "suppressed", "verified_identity_required")
            await scheduler_jobs.complete(job["job_id"], job["claim_token"], now=now)
            return "suppressed"
        if await recipient_preferences.is_opted_out(self.config.whatsapp_business_account_id or "",
                                                    self.config.whatsapp_phone_number_id or "", phone):
            await self.reminders.set_status(reminder["reminder_id"], "suppressed", "recipient_opted_out")
            await scheduler_jobs.complete(job["job_id"], job["claim_token"], now=now)
            return "suppressed"
        # Scheduled notifications have no incoming-message ID or 24-hour window.
        # Require an explicitly configured approved template; otherwise record suppression.
        template = self.config.reminder_template_name.strip()
        if not template:
            await self.reminders.set_status(reminder["reminder_id"], "suppressed", "approved_template_unavailable")
            await scheduler_jobs.complete(job["job_id"], job["claim_token"], now=now)
            return "suppressed"
        # Set the provenance state before creating the outbox row. If the
        # process stops between these writes, scheduler retry repeats the
        # unique outbox insert and safely completes the handoff.
        await self.reminders.set_status(reminder["reminder_id"], "queued", None)
        queued = await outbox.queue_scheduled_notification(
            reminder, student, template, self.config.reminder_template_language,
            self.config.whatsapp_business_account_id or "", self.config.whatsapp_phone_number_id or "",
        )
        # False means an idempotent outbox duplicate; the existing row owns delivery.
        await scheduler_jobs.complete(job["job_id"], job["claim_token"], now=now)
        return "queued" if queued else "already_queued"

    async def _student(self, student_id):
        if not ObjectId.is_valid(student_id):
            raise ValueError("invalid student owner")
        student = await self.students.get_student_by_id(ObjectId(student_id))
        if student is None:
            raise ValueError("student owner not found")
        return student

    async def _source_is_current(self, student_id, reminder):
        source_id = reminder.get("source_record_id")
        kind = reminder.get("reminder_type")
        if kind == "custom":
            return True
        if kind in {"assignment", "overdue_work"}:
            record_type = reminder.get("source_record_type") or ("assignment" if kind == "assignment" else "task")
            records = await self.academics.list(student_id, record_type, status="open", limit=200)
            return any(row.id == source_id and row.title == reminder.get("title")
                       and row.due_date.isoformat() == reminder.get("source_due_date")
                       and (row.due_time.isoformat() if row.due_time else None) == reminder.get("source_due_time")
                       for row in records)
        if kind == "exam":
            records = await self.exams.list(student_id, period="all", limit=200)
            return any(row.id == source_id and row.title == reminder.get("title") and row.preparation_status != "ready"
                       and row.exam_date.isoformat() == reminder.get("source_due_date")
                       and (row.exam_time.isoformat() if row.exam_time else None) == reminder.get("source_due_time")
                       for row in records)
        if kind == "study_session" and self.plans is not None:
            plans = await self.plans.list_for_student(student_id)
            return any(session.get("session_id") == source_id and session.get("state") == "pending"
                       and session.get("source_title") == reminder.get("title")
                       and _parse_datetime(session.get("starts_at")) == reminder.get("event_at")
                       for doc in plans for session in doc.get("current", {}).get("sessions", []))
        return False

    async def is_source_current(self, student_id: str, reminder_id: str) -> bool:
        """Recheck scheduled source ownership/state immediately before dispatch."""
        reminder = await self.reminders.get(student_id, reminder_id)
        return bool(reminder and reminder.get("status") == "queued"
                    and await self._source_is_current(student_id, reminder))

    async def _preferences(self, student):
        saved = await self.reminders.get_preferences(str(student["_id"]))
        if saved:
            return ReminderPreferences.model_validate({**saved, "student_id": str(student["_id"])})
        return ReminderPreferences(student_id=str(student["_id"]), opted_in=False,
                                   timezone=student.get("timezone", "Asia/Kolkata"), updated_at=self.clock())

    def _document(self, student, event_key, kind, source_id, title, content, due, event_at, now, *, source_type=None, source_due_date=None, source_due_time=None):
        return {"reminder_id": f"rem_{event_key[:32]}", "student_id": student["_id"], "event_key": event_key,
                "reminder_type": kind, "source_record_id": source_id, "source_record_type": source_type,
                "title": title, "content": content,
                "remind_at": due.astimezone(timezone.utc), "event_at": event_at,
                "source_due_date": source_due_date.isoformat() if source_due_date else None,
                "source_due_time": source_due_time.isoformat() if source_due_time else None,
                "status": "scheduled", "suppression_reason": None, "created_at": now, "updated_at": now}

    def _reminder_time(self, event_date, exact_time, lead_minutes, zone, preferences):
        if exact_time is not None:
            event_at = _event_datetime(event_date, exact_time, zone)
            desired = event_at - timedelta(minutes=lead_minutes)
        else:
            days = max(1, (lead_minutes + 1439) // 1440)
            desired = self._date_only_at(event_date - timedelta(days=days), zone, preferences)
        scheduled = _within_notification_hours(desired, zone, preferences)
        now = self.clock().astimezone(timezone.utc)
        if scheduled < now:
            # If reconciliation first sees an upcoming event after its reminder
            # lead time, notify at the next permitted local time instead of
            # creating a job that immediately expires as stale.
            scheduled = _within_notification_hours(now, zone, preferences)
        return scheduled

    def _date_only_at(self, day, zone, preferences):
        local_time = time.fromisoformat(self.config.reminder_date_only_local_time)
        return _within_notification_hours(datetime.combine(day, local_time, zone), zone, preferences)

    @staticmethod
    def _within_preferred_window(now, preferences):
        local_time = now.astimezone(ZoneInfo(preferences.timezone)).time()
        if not preferences.preferred_start <= local_time <= preferences.preferred_end:
            return False
        return not (preferences.quiet_start and preferences.quiet_end and
                    _time_in_range(local_time, preferences.quiet_start, preferences.quiet_end))


def _event_datetime(day, clock, zone):
    if day is None or clock is None:
        return None
    return datetime.combine(day, clock, zone).astimezone(timezone.utc)


def _parse_datetime(value):
    if isinstance(value, datetime):
        return value.astimezone(timezone.utc) if value.tzinfo else value.replace(tzinfo=timezone.utc)
    if isinstance(value, str):
        try:
            parsed = datetime.fromisoformat(value.replace("Z", "+00:00"))
        except ValueError:
            return None
        return parsed.astimezone(timezone.utc) if parsed.tzinfo else parsed.replace(tzinfo=timezone.utc)
    return None


def _within_notification_hours(value, zone, preferences):
    local = value.astimezone(zone)
    if preferences.quiet_start and preferences.quiet_end:
        if _time_in_range(local.time(), preferences.quiet_start, preferences.quiet_end):
            local = datetime.combine(local.date(), preferences.quiet_end, zone)
    if local.time() < preferences.preferred_start:
        local = datetime.combine(local.date(), preferences.preferred_start, zone)
    elif local.time() > preferences.preferred_end:
        local = datetime.combine(local.date() + timedelta(days=1), preferences.preferred_start, zone)
    return local.astimezone(timezone.utc)


def _time_in_range(value, start, end):
    return start <= value < end if start <= end else value >= start or value < end


def _lead_minutes(value):
    leads = sorted({int(x.strip()) for x in value.split(",") if x.strip()}, reverse=True)
    if not leads or any(x < 1 or x > 10080 for x in leads):
        raise ValueError("exam reminder lead values must be 1 to 10080 minutes")
    return leads


def _key(value):
    return hashlib.sha256(value.encode()).hexdigest()
