"""Deterministic, context-scoped study planning and session lifecycle rules."""

from datetime import date, datetime, time, timedelta, timezone
import hashlib
import json
from uuid import uuid4
from zoneinfo import ZoneInfo

from bson import ObjectId

from app.database.study_plan_repository import StudyPlanConflict, StudyPlanRepository
from app.schemas.ai_agent import StudentAgentContext, StudySessionItem
from app.schemas.study_plan import PlannedSession, StudyPlanPreview, StudyPlanSnapshot, UnscheduledWork


DEFAULT_WEIGHTS = {
    "deadline_proximity": 0.25,
    "academic_importance": 0.20,
    "overdue": 0.15,
    "exam_urgency": 0.20,
    "remaining_workload": 0.10,
    "explicit_priority": 0.10,
}


class StudyPlanningService:
    def __init__(self, repository: StudyPlanRepository, context_provider, *, clock=None,
                 weights: dict[str, float] | None = None, session_block_minutes: int = 50,
                 break_minutes: int = 10):
        self.repository = repository
        self.context_provider = context_provider
        self.clock = clock or (lambda: datetime.now(timezone.utc))
        self.weights = weights or dict(DEFAULT_WEIGHTS)
        if set(self.weights) != set(DEFAULT_WEIGHTS) or abs(sum(self.weights.values()) - 1) > 1e-8:
            raise ValueError("planning weights must be complete and total 1")
        if session_block_minutes < 1 or break_minutes < 0:
            raise ValueError("invalid study block settings")
        self.session_block_minutes = session_block_minutes
        self.break_minutes = break_minutes

    async def preview(self, student_id: str, *, period: str, start_date: date,
                      available_minutes: int, subjects: list[str], preferences: dict[str, str],
                      priority_overrides: dict[str, str] | None = None,
                      adaptive_session_block_minutes: int | None = None,
                      adaptive_workload_adjustments: dict[str, int] | None = None) -> StudyPlanPreview:
        context = await self._context(student_id)
        if period not in {"daily", "weekly"} or available_minutes < 1 or available_minutes > 1440:
            raise ValueError("invalid planning window")
        if any(s not in context.subjects for s in subjects) or (context.subjects and not subjects):
            raise ValueError("subjects must come from authorized student context")
        block_minutes = adaptive_session_block_minutes or self.session_block_minutes
        if not 20 <= block_minutes <= 90:
            raise ValueError("adaptive session block must be between 20 and 90 minutes")
        zone = ZoneInfo(context.timezone)
        now = self.clock()
        if now.tzinfo is None or now.utcoffset() is None:
            raise ValueError("planner clock must be timezone-aware")
        now = now.astimezone(timezone.utc)
        window_days = 1 if period == "daily" else 7
        today_local = now.astimezone(zone).date()
        start_date = max(start_date, today_local)
        selector_start = start_date.isoformat()
        existing = await self.repository.get(student_id, period, start_date)
        expected_plan_version = int(existing.get("plan_version", 0)) if existing else 0
        expected_state_version = int(existing.get("state_version", 0)) if existing else 0
        overrides = priority_overrides or {}
        for reference in overrides:
            matches = [r for r in [*context.tasks, *context.assignments, *context.exams]
                       if r.title.casefold() == reference.casefold()]
            if len(matches) != 1:
                raise ValueError("priority override must identify one authorized academic record")
        items = self._work_items(context, set(subjects), start_date, window_days, today_local, overrides)
        raw_source_items = [dict(item) for item in items]
        for item in items:
            adjusted = (adaptive_workload_adjustments or {}).get(item["source_id"])
            if adjusted is not None:
                if not isinstance(adjusted, int) or isinstance(adjusted, bool) or not 1 <= adjusted <= 100_000:
                    raise ValueError("adaptive workload estimate is invalid")
                item["minutes"] = adjusted
        if existing:
            completed_minutes: dict[str, int] = {}
            for session in existing.get("current", {}).get("sessions", []):
                if session.get("state") == "completed" and session.get("actual_completed_minutes") is not None:
                    source_id = session.get("source_record_id")
                    completed_minutes[source_id] = completed_minutes.get(source_id, 0) + session["actual_completed_minutes"]
            for item in items:
                if item["minutes"] is not None:
                    item["minutes"] = max(0, item["minutes"] - completed_minutes.get(item["source_id"], 0))
            items = [item for item in items if item["minutes"] != 0]
        items.sort(key=lambda item: (
            -item["score"], item["due_date"] or date.max, item["type"],
            item["title"].casefold(), item["source_id"],
        ))
        generated: list[PlannedSession] = []
        unscheduled: list[UnscheduledWork] = []
        for item in items:
            if item["minutes"] is None:
                unscheduled.append(UnscheduledWork(source_title=item["title"], subject=item["subject"],
                                                   remaining_minutes=None, reason="missing_duration_estimate"))
                continue
            remaining = item["minutes"]
            for day_offset in range(window_days):
                day = start_date + timedelta(days=day_offset)
                start, end = self._day_window(day, zone, preferences, context, now)
                cursor = start
                day_used = 0
                for session in generated:
                    if session.starts_at.astimezone(zone).date() == day:
                        day_used += session.planned_duration_minutes
                        finish = session.starts_at + timedelta(minutes=session.planned_duration_minutes)
                        # Include scheduled breaks between sessions in the cursor.
                        cursor = max(cursor, finish + timedelta(minutes=self.break_minutes))
                cursor = max(cursor, now.astimezone(zone) if day == today_local else cursor)
                day_remaining = max(0, available_minutes - day_used)
                while remaining > 0 and day_remaining > 0 and cursor < end:
                    room = int((end - cursor).total_seconds() // 60)
                    chunk = min(remaining, block_minutes, room, day_remaining)
                    if chunk <= 0:
                        break
                    generated.append(PlannedSession(
                        session_id=uuid4().hex, source_record_id=item["source_id"], source_type=item["type"],
                        source_title=item["title"], subject=item["subject"], starts_at=cursor,
                        planned_duration_minutes=chunk, priority_score=item["score"],
                        priority_explanation=item["explanation"], duration_is_estimated=True,
                    ))
                    remaining -= chunk
                    day_remaining -= chunk
                    cursor += timedelta(minutes=chunk + self.break_minutes)
                if remaining == 0:
                    break
            if remaining:
                unscheduled.append(UnscheduledWork(source_title=item["title"], subject=item["subject"],
                                                   remaining_minutes=remaining,
                                                   reason="insufficient_available_time" if generated else "outside_plan_window"))
        if existing:
            previous = existing.get("current", {})
            preserved = [PlannedSession.model_validate(x) for x in previous.get("sessions", []) if x.get("state") == "completed"]
            generated = preserved + generated
        generated.sort(key=lambda s: (s.starts_at, -s.priority_score, s.source_record_id))
        source_ids = sorted({item["source_id"] for item in items})
        source_digest = _digest(sorted((self._digest_record(i) for i in raw_source_items), key=lambda x: x["source_id"]))
        plan_id = existing.get("plan_id") if existing else uuid4().hex
        plan = StudyPlanSnapshot(
            plan_id=plan_id, period=period, start_date=start_date, plan_version=expected_plan_version + 1,
            generated_at=now, timezone=context.timezone, sessions=generated, unscheduled_work=unscheduled,
            academic_source_ids=source_ids, source_digest=source_digest,
        )
        operation_digest = _digest(plan.model_dump(mode="json"))
        plan.operation_digest = operation_digest
        return StudyPlanPreview(plan=plan, expected_plan_version=expected_plan_version,
                                expected_state_version=expected_state_version)

    async def save_preview(self, student_id: str, preview: StudyPlanPreview, operation_id: str) -> StudyPlanSnapshot:
        # Revalidate ownership and source freshness at commit time.
        context = await self._context(student_id)
        current = self._work_items(context, set(context.subjects), preview.plan.start_date,
                                   1 if preview.plan.period == "daily" else 7,
                                   self.clock().astimezone(ZoneInfo(context.timezone)).date(), {})
        source_digest = _digest(sorted((self._digest_record(i) for i in current if i["source_id"] in preview.plan.academic_source_ids),
                                       key=lambda x: x["source_id"]))
        if source_digest != preview.plan.source_digest:
            raise StudyPlanConflict("source_context_changed_after_preview")
        payload = preview.model_dump(mode="json")
        payload["plan"]["operation_digest"] = _digest({"operation_id": operation_id, "plan": payload["plan"]})
        try:
            stored = await self.repository.save_preview(student_id, payload, operation_id)
        except StudyPlanConflict:
            raise
        return StudyPlanSnapshot.model_validate(stored["current"])

    async def prepare(self, student_id: str, *, period: str, start_date: date, available_minutes: int,
                      subjects: list[str], preferences: dict[str, str], priority_overrides: dict[str, str] | None = None,
                      operation_id: str) -> StudyPlanPreview:
        preview = await self.preview(student_id, period=period, start_date=start_date,
                                     available_minutes=available_minutes, subjects=subjects,
                                     preferences=preferences, priority_overrides=priority_overrides)
        return preview

    async def ranked_priorities(self, student_id: str, on_date: date | None = None) -> list[dict]:
        """Expose the existing deterministic scoring order for briefing text."""
        context = await self._context(student_id)
        zone = ZoneInfo(context.timezone)
        today = on_date or self.clock().astimezone(zone).date()
        items = self._work_items(context, set(context.subjects), today, 1, today, {})
        items.sort(key=lambda item: (-item["score"], item["due_date"] or date.max,
                                     item["type"], item["title"].casefold(), item["source_id"]))
        return [{"source_id": item["source_id"], "title": item["title"], "subject": item["subject"],
                 "score": item["score"], "explanation": item["explanation"]} for item in items]

    async def update_session(self, student_id: str, *, period: str, start_date: date, plan_version: int,
                             state_version: int, session_id: str, new_state: str, operation_id: str,
                             actual_completed_minutes: int | None = None) -> StudyPlanSnapshot:
        if new_state not in {"in_progress", "completed", "skipped"}:
            raise ValueError("invalid session state transition")
        if actual_completed_minutes is not None and not 0 <= actual_completed_minutes <= 1440:
            raise ValueError("actual completed duration is outside the supported range")
        if actual_completed_minutes is not None and new_state != "completed":
            raise ValueError("actual duration may be recorded only when explicitly completing a session")
        current = await self.repository.get(student_id, period, start_date)
        if current and operation_id in current.get("applied_session_operations", []):
            return StudyPlanSnapshot.model_validate(current["current"])
        if not current or current.get("plan_version") != plan_version or current.get("state_version") != state_version:
            raise StudyPlanConflict("stale_plan_or_state_version")
        sessions = current.get("current", {}).get("sessions", [])
        match = next((s for s in sessions if s.get("session_id") == session_id), None)
        if not match or match.get("state") not in {"pending", "in_progress"}:
            raise StudyPlanConflict("session_state_conflict")
        if new_state in {"in_progress", "completed"}:
            starts_at = match.get("starts_at")
            if isinstance(starts_at, str):
                starts_at = datetime.fromisoformat(starts_at.replace("Z", "+00:00"))
            if not isinstance(starts_at, datetime) or starts_at.tzinfo is None or starts_at.utcoffset() is None:
                raise StudyPlanConflict("session_start_time_unavailable")
            if self.clock().astimezone(timezone.utc) < starts_at.astimezone(timezone.utc):
                raise StudyPlanConflict("session_not_started")
        changes = {"state": new_state}
        if new_state == "completed":
            changes["actual_completed_minutes"] = actual_completed_minutes
            changes["completed_at"] = self.clock().astimezone(timezone.utc)
        changed = await self.repository.update_session(
            student_id, {"period": period, "start_date": start_date.isoformat(), "plan_version": plan_version},
            state_version, operation_id, session_id, changes,
        )
        if changed is None:
            current = await self.repository.get(student_id, period, start_date)
            if current and operation_id in current.get("applied_session_operations", []):
                return StudyPlanSnapshot.model_validate(current["current"])
            raise StudyPlanConflict("concurrent_session_state_change")
        return StudyPlanSnapshot.model_validate(changed["current"])

    async def list_sessions(self, student_id: str, *, from_date: date | None = None,
                            to_date: date | None = None) -> tuple[str, list[StudySessionItem]]:
        """List only current plan sessions owned by this verified student."""
        if from_date and to_date and from_date > to_date:
            raise ValueError("session date range is invalid")
        context = await self._context(student_id)
        zone = ZoneInfo(context.timezone)
        documents = await self.repository.list_for_student(student_id, limit=1000)
        sessions: list[StudySessionItem] = []
        for document in documents:
            current = document.get("current")
            if not isinstance(current, dict):
                continue
            plan = StudyPlanSnapshot.model_validate(current)
            for session in plan.sessions:
                local_date = session.starts_at.astimezone(zone).date()
                if from_date and local_date < from_date:
                    continue
                if to_date and local_date > to_date:
                    continue
                sessions.append(StudySessionItem(
                    period=plan.period,
                    start_date=plan.start_date,
                    plan_version=plan.plan_version,
                    state_version=int(document.get("state_version", 0)),
                    session_id=session.session_id,
                    activity=session.source_title,
                    subject=session.subject,
                    starts_at=session.starts_at,
                    planned_duration_minutes=session.planned_duration_minutes,
                    state=session.state,
                    actual_completed_minutes=session.actual_completed_minutes,
                    duration_is_estimated=session.duration_is_estimated,
                ))
        sessions.sort(key=lambda item: (item.starts_at, item.session_id, item.period, item.start_date))
        return context.timezone, sessions

    async def _context(self, student_id: str) -> StudentAgentContext:
        if not ObjectId.is_valid(student_id):
            raise ValueError("student identity is invalid")
        context = StudentAgentContext.model_validate(await self.context_provider.get_context(student_id))
        if context.student_id != student_id:
            raise ValueError("student context authorization failed")
        return context

    def _work_items(self, context, subjects, start_date, days, today, overrides):
        end_date = start_date + timedelta(days=days - 1)
        result = []
        records = [*context.tasks, *context.assignments, *context.exams]
        for record in records:
            if not record.source_record_id:
                continue
            if record.subject is None:
                # Unassigned work is eligible only for the whole authorized profile
                # scope. A real subject filter cannot safely infer its subject.
                if subjects != set(context.subjects):
                    continue
            elif record.subject not in subjects:
                continue
            if record.status in {"completed", "ready", "deleted"}:
                continue
            if record.record_type == "exam" and record.due_date is not None and record.due_date < today:
                continue
            if record.due_date and record.due_date < start_date - timedelta(days=365):
                # Keep overdue work visible regardless of its old date.
                pass
            minutes = record.estimated_minutes
            score, explanation = self._score(record, today, overrides)
            result.append({"source_id": record.source_record_id, "type": record.record_type or "task",
                           "title": record.title, "subject": record.subject, "due_date": record.due_date,
                           "minutes": minutes, "priority": record.priority, "score": score, "explanation": explanation})
        return result

    def _score(self, record, today, overrides):
        days = (record.due_date - today).days if record.due_date else None
        proximity = 0 if days is None else (100 if days <= 0 else 85 if days <= 2 else 65 if days <= 7 else 40 if days <= 14 else 20)
        overdue = 100 if days is not None and days < 0 else 0
        importance = {"task": 50, "assignment": 75, "exam": 90}.get(record.record_type, 50)
        exam_urgency = (100 if days is not None and days <= 2 else 75 if days is not None and days <= 7 else 45 if days is not None and days <= 14 else 15) if record.record_type == "exam" else 0
        workload = min(100, (record.estimated_minutes or 0) / 120 * 100)
        explicit = {"low": 25, "medium": 60, "high": 100}.get(overrides.get(record.title, record.priority), 60)
        values = {"deadline_proximity": proximity, "academic_importance": importance, "overdue": overdue,
                  "exam_urgency": exam_urgency, "remaining_workload": workload, "explicit_priority": explicit}
        score = round(sum(values[k] * self.weights[k] for k in self.weights), 4)
        rationale = ", ".join(f"{k.replace('_', ' ')} {values[k]:g}/100" for k in self.weights if values[k])
        return score, f"Score {score:.2f}/100 from {rationale or 'no urgency factors'}; deterministic deadline/title tie-breaks."

    def _day_window(self, day, zone, preferences, context, now):
        start_text = preferences.get("study_start", context.study_preferences.study_start or "08:00")
        end_text = preferences.get("study_end", context.study_preferences.study_end or "20:00")
        start_local = datetime.combine(day, time.fromisoformat(start_text), zone)
        end_local = datetime.combine(day, time.fromisoformat(end_text), zone)
        if end_local <= start_local:
            raise ValueError("study end must be after study start within the same day")
        current_local = now.astimezone(zone)
        if day == current_local.date():
            start_local = max(start_local, current_local)
        return start_local, end_local

    @staticmethod
    def _digest_record(item):
        return {"source_id": item["source_id"], "type": item["type"], "title": item["title"],
                "subject": item["subject"], "due_date": item["due_date"].isoformat() if item["due_date"] else None,
                "minutes": item["minutes"], "priority": item["priority"]}


def _digest(value) -> str:
    return hashlib.sha256(json.dumps(value, sort_keys=True, separators=(",", ":"), default=str).encode()).hexdigest()
