"""Verified WhatsApp adapter for the internal agent and structured self-service controls."""

import json
import logging
import re
from datetime import date, datetime, timedelta, timezone
from zoneinfo import ZoneInfo
from uuid import uuid4

from app.ai.intent_classifier import AcademicIntentClassifier, SUBJECT_ABBREVIATIONS
from app.ai.tool_registry import ToolDispatchError, ToolExecutionContext
from app.schemas.ai_agent import (
    AssignmentListArgs,
    ExamListArgs,
    PendingStudentMemory,
    ProgressArgs,
    PendingAgentOperation,
    PendingStudyPlanOffer,
    ReminderListArgs,
    StudySessionItem,
    StudySessionListArgs,
    StudySessionUpdateArgs,
    StudentAgentContext,
    TaskListArgs,
)
from app.schemas.adaptive_learning import RecommendationFeedbackInput
from app.schemas.ai_agent import AgentIdentityContext, AgentResponse
from app.schemas.student_memory import StudentMemoryCreate
from app.services.student_memory_service import StudentMemoryService

logger = logging.getLogger(__name__)


class WhatsAppAcademicAgentService:
    """Keep command controls deterministic and delegate ordinary requests to the agent."""

    def __init__(self, agent, memory: StudentMemoryService | None = None):
        self.agent = agent
        self.memory = memory

    async def handle(
        self, text: str, *, identity: AgentIdentityContext,
        synthetic_input: bool = False, source_message_id: str | None = None,
        external_data_authorized: bool = False,
    ) -> AgentResponse:
        if not identity.verified or not identity.student_id:
            return AgentResponse(status="unauthorized", message="A verified student identity is required.")
        cached = await self._cached_response(identity, source_message_id)
        if cached is not None:
            return cached
        clean = text.strip()
        command = " ".join(clean.casefold().strip().rstrip("?.! ").split())
        decision = self._natural_confirmation(clean)
        normalized_command = decision.casefold() if decision else command
        if self.memory is not None and normalized_command in {"confirm", "cancel"}:
            pending_response = await self._resolve_pending_memory(identity, normalized_command)
            if pending_response is not None:
                return await self._remember_control_response(identity, source_message_id, pending_response)
        plan_offer_response = await self._plan_offer_followup(clean, identity, source_message_id)
        if plan_offer_response is not None:
            return plan_offer_response
        routed_text = decision or text
        routed_clean = decision or clean
        if re.match(r"^(?:please\s+)?remember\b", routed_clean, re.I):
            response = await self._prepare_memory_request(routed_clean, identity)
            return await self._remember_control_response(identity, source_message_id, response)
        try:
            memory_response = await self._memory_control_command(routed_clean, identity)
        except Exception:
            memory_response = AgentResponse(status="unavailable", message="That memory request could not be completed right now.")
        if memory_response is not None:
            return await self._remember_control_response(identity, source_message_id, memory_response)
        session_response = await self._study_session_command(routed_clean, identity)
        if session_response is not None:
            return await self._remember_control_response(identity, source_message_id, session_response)
        guidance_response = await self._smart_academic_guidance(clean, identity)
        if guidance_response is not None:
            return await self._remember_control_response(identity, source_message_id, guidance_response)
        response = None
        try:
            response = await self._deterministic_read_command(routed_clean, identity)
            if response is None and command in {"recommendations", "show recommendations", "show my recommendations", "what should i study next", "what should i focus on next"}:
                response = await self._show_recommendations(identity)
            match = re.fullmatch(r"recommendation ([A-Za-z0-9-]{1,64}) (accept|dismiss|correct)(?:\s+(.{1,400}))?", clean, re.I)
            if response is None and match:
                action = {
                    "accept": "accepted",
                    "dismiss": "dismissed",
                    "correct": "corrected",
                }[match.group(2).casefold()]
                correction = match.group(3).strip() if match.group(3) else None
                if (action == "corrected") != bool(correction):
                    response = AgentResponse(status="clarification", message="For correction, use: RECOMMENDATION <id> CORRECT <assumption>.", clarification_needed=True)
                else:
                    response = await self._feedback(identity, match.group(1), action, correction)
            if response is None and self._is_recommendation_dismissal(clean):
                response = await self._dismiss_unambiguous_recommendation(identity)
            if response is None and self._recommendation_choice_index(clean) is not None:
                response = await self._dismiss_recommendation_choice(identity, self._recommendation_choice_index(clean))
        except Exception:
            # Never reflect student content, provider output, or database errors.
            response = AgentResponse(status="unavailable", message="That request could not be completed right now.")
        if response is not None:
            return await self._remember_control_response(identity, source_message_id, response)
        response = await self.agent.handle(
            routed_text, identity=identity, synthetic_input=synthetic_input,
            source_message_id=source_message_id,
            external_data_authorized=external_data_authorized,
        )
        response = self._format_agent_response(AgentResponse.model_validate(response))
        return await self._remember_control_response(identity, source_message_id, response)

    async def _plan_offer_followup(self, text: str, identity, source_message_id):
        store, key = self._conversation_store(identity)
        if store is None:
            return None
        try:
            memory = await store.get(key, student_id=identity.student_id)
        except Exception:
            return None
        offer = memory.pending_plan_offer
        if offer is None or memory.pending_operation is not None or offer.student_id != identity.student_id:
            return None
        clean = " ".join(text.casefold().strip().rstrip("?.! ").split())
        now = self._agent_now()
        if offer.expires_at <= now:
            memory.pending_plan_offer = None
            await store.save(key, memory)
            return None
        cancel = clean in {"no", "no thanks", "not now", "cancel", "cancel that", "never mind", "no, thanks"}
        if cancel:
            memory.pending_plan_offer = None
            await store.save(key, memory)
            response = AgentResponse(status="deterministic", message="Okay, I won't prepare a study plan. Nothing was saved.")
            return await self._remember_control_response(identity, source_message_id, response)
        accepted = clean in {"yes", "confirm", "yes please", "sure", "please do", "go ahead", "yes, please",
                             "that would help", "prepare it", "make a plan", "yes, make a plan"}
        minutes = self._available_minutes(text)
        if not accepted and not (offer.available_minutes is None and minutes is not None):
            memory.pending_plan_offer = None
            await store.save(key, memory)
            return None
        if minutes is not None:
            offer = offer.model_copy(update={"available_minutes": minutes})
            memory.pending_plan_offer = offer
            await store.save(key, memory)
        prepare = getattr(self.agent, "prepare_study_plan_preview", None)
        if not callable(prepare):
            return AgentResponse(status="unavailable", message="Study-plan previews are unavailable right now.")
        try:
            response = AgentResponse.model_validate(await prepare(identity, offer))
        except Exception:
            response = AgentResponse(status="unavailable", message="I couldn't prepare a study plan preview right now. Please try again.")
        response = self._format_agent_response(response)
        return await self._remember_control_response(identity, source_message_id, response)

    async def _smart_academic_guidance(self, text: str, identity: AgentIdentityContext) -> AgentResponse | None:
        clean = " ".join(text.casefold().strip().rstrip("?.! ").split())
        prioritize = bool(re.search(r"\b(?:what should i (?:study|focus on)|what do i focus on first|what should i do first|i only have .{1,35} to study today)\b", clean))
        behind = any(phrase in clean for phrase in ("am i falling behind", "am i behind", "falling behind"))
        weekly_load = any(phrase in clean for phrase in ("too much academic work this week", "too much work this week", "workload this week"))
        finish_before = "finish" in clean and "before" in clean and ("assignment" in clean or "deadline" in clean)
        if not (prioritize or behind or weekly_load or finish_before):
            return None
        provider = getattr(self.agent, "context_provider", None)
        planner = getattr(self.agent, "study_planning_service", None)
        if provider is None or planner is None:
            logger.error("smart_prioritization_failed stage=dependency_resolution error_type=missing_dependency")
            return AgentResponse(status="unavailable", message="I can't review your academic workload right now. Please try again.")
        stage = "context_load"
        try:
            context = await provider.get_context(identity.student_id)
            if context.student_id != identity.student_id:
                return AgentResponse(status="unauthorized", message="I couldn't verify access to that student account.")
            now = self._agent_now()
            from zoneinfo import ZoneInfo
            today = now.astimezone(ZoneInfo(context.timezone)).date()
            rows = [*context.tasks, *context.assignments, *context.exams]
            open_rows = [row for row in rows if row.status not in {"completed", "ready", "deleted"}]
            minutes = self._available_minutes(text)
            if minutes is None:
                minutes = context.study_preferences.daily_study_minutes
            stage = "priority_ranking"
            ranked = await planner.ranked_priorities(identity.student_id, today)
            by_source = {row.source_record_id: row for row in open_rows if row.source_record_id}
            ordered = [by_source[item["source_id"]] for item in ranked if item["source_id"] in by_source]
            recommendation_service = getattr(self.agent, "recommendation_service", None)
            stage = "recommendations"
            recommendations = await recommendation_service.generate(
                identity.student_id, period="weekly" if weekly_load else "daily", limit=5,
            ) if recommendation_service is not None else []

            if behind:
                overdue = [row for row in open_rows if row.due_date is not None and row.due_date < today]
                progress_service = getattr(self.agent, "progress_service", None)
                stage = "progress_report"
                progress = await progress_service.report(identity.student_id, period="weekly", include_recommendations=False) if progress_service is not None else None
                overdue_count = (progress.overdue_tasks + progress.overdue_assignments) if progress is not None else len(overdue)
                if overdue_count:
                    names = ", ".join(row.title for row in overdue[:3])
                    label = f": {names}" if names else ""
                    return AgentResponse(status="tool_result", tool_status="success", intent="view_progress",
                        message=f"Your weekly records show {overdue_count} overdue task(s) or assignment(s){label}. This reflects recorded deadlines, not your academic ability.")
                return AgentResponse(status="tool_result", tool_status="success", intent="view_progress",
                    message="I don't see any overdue open work in your recorded tasks, assignments, or exams. That only reflects the records I can access.")

            if weekly_load or finish_before:
                selected = [row for row in open_rows if row.record_type == "assignment"] if finish_before else [
                    row for row in open_rows if row.due_date is not None and row.due_date <= today + timedelta(days=6)
                ]
                known = [row.estimated_minutes for row in selected if row.estimated_minutes is not None]
                missing = sum(row.estimated_minutes is None for row in selected)
                total = sum(known)
                if not selected:
                    message = "I don't see any open assignments with recorded deadlines to assess." if finish_before else "I don't see open academic work due this week in the records I can access."
                elif minutes is None:
                    amount = f"about {total} minutes in recorded estimates" if total else "some recorded work"
                    message = f"I found {amount}, but your available study time isn't recorded, so I can't tell whether it fits."
                elif finish_before and any(row.due_date is None for row in selected):
                    message = "Some pending assignments don't have a recorded deadline, so I can't assess whether all of them fit before their deadlines."
                else:
                    days = 7 if weekly_load else max(1, min(365, ((max((r.due_date for r in selected if r.due_date), default=today) - today).days + 1)))
                    capacity = minutes * days
                    label = "this week" if weekly_load else "before the latest recorded assignment deadline"
                    overdue = sum(row.due_date is not None and row.due_date < today for row in selected)
                    if missing:
                        known_text = f" Recorded estimates total {total} minutes." if total else ""
                        conclusion = f"{missing} item(s) have no duration estimate, so I can't determine whether everything will fit.{known_text}"
                    elif finish_before and overdue:
                        conclusion = f"{overdue} assignment(s) already have past recorded deadlines, so they can't be completed before those dates. The recorded estimate for the selected work is about {total} minutes."
                    elif finish_before:
                        cumulative = 0
                        conflict = None
                        for deadline in sorted({row.due_date for row in selected if row.due_date is not None}):
                            cumulative += sum(row.estimated_minutes or 0 for row in selected if row.due_date == deadline)
                            deadline_capacity = minutes * max(1, (deadline - today).days + 1)
                            if cumulative > deadline_capacity:
                                conflict = (deadline, cumulative, deadline_capacity)
                                break
                        if conflict:
                            deadline, required, available = conflict
                            conclusion = (f"By {deadline.strftime('%d %B')}, the recorded estimates add up to about {required} minutes, "
                                          f"while your daily availability provides about {available} minutes. One or more deadlines may be at risk.")
                        else:
                            latest = max(row.due_date for row in selected if row.due_date is not None)
                            deadline_capacity = minutes * max(1, (latest - today).days + 1)
                            conclusion = (f"The recorded estimates total about {total} minutes, within roughly {deadline_capacity} minutes "
                                          f"of daily availability before the latest recorded deadline ({latest.strftime('%d %B')}).")
                    elif total > capacity:
                        basis = (f"your saved daily target of {minutes} minutes" if self._available_minutes(text) is None
                                 else f"the {minutes} minutes you said you have each day")
                        capacity_text = f"{capacity} minutes ({basis} across the period)"
                        conclusion = f"The recorded estimates total about {total} minutes, above the {capacity_text} {label}. Some work may need more time or an earlier start."
                    else:
                        basis = (f"your saved daily target of {minutes} minutes" if self._available_minutes(text) is None
                                 else f"the {minutes} minutes you said you have each day")
                        capacity_text = f"{capacity} minutes ({basis} across the period)"
                        conclusion = f"The recorded estimates total about {total} minutes, within the {capacity_text} {label}; the estimate may change as work or availability changes."
                    message = conclusion
                return AgentResponse(status="tool_result", tool_status="success", intent="view_progress", message=message[:900])

            if not ordered:
                message = ("I don't see open tasks, assignments, or upcoming exams to prioritize from your current records."
                           if not open_rows else "I found open work, but the study planner couldn't rank it from the recorded details available.")
                return AgentResponse(status="tool_result", tool_status="success", intent="generate_study_plan", message=message)
            first = ordered[0]
            if first.due_date is None:
                why = "it is the highest-ranked open item in your recorded priorities"
            elif first.due_date < today:
                why = f"its recorded deadline ({first.due_date.strftime('%d %B')}) has passed"
            else:
                why = f"its recorded deadline is {first.due_date.strftime('%d %B')}"
            if first.priority == "high":
                why += " and it is marked high priority"
            detail = f"I'd focus on {first.title}"
            if first.subject:
                detail += f" ({first.subject})"
            message = f"Based on your recorded work, {detail} first because {why}."
            if minutes is not None:
                message += f" You have {minutes} minutes available today" if self._available_minutes(text) is not None else f" Your saved daily study target is {minutes} minutes"
                message += "."
            stage = "student_memory"
            facts = await self.memory.retrieve(identity.student_id, query="difficult subject study preference", limit=8) if self.memory else []
            explicit_difficulty = any(f.kind == "difficult_subject" and f.provenance == "explicit_student" and f.subject and f.subject.casefold() == first.subject.casefold() for f in facts) if first.subject else False
            recommended_difficulty = any(item.recommendation_type == "difficult_subject" and any(
                evidence.reference.casefold() == f"subject:{first.subject}".casefold() for evidence in item.evidence
            ) for item in recommendations) if first.subject else False
            if first.subject and (explicit_difficulty or recommended_difficulty):
                message += f" You've also mentioned that {first.subject} is difficult for you."
            if first.estimated_minutes is None:
                message += " No duration estimate is recorded for this item."
            elif minutes is not None:
                message += f" Its recorded estimate is about {first.estimated_minutes} minutes."
                if first.estimated_minutes > minutes:
                    message += " That's more than today's available time, so a plan would schedule only what fits."
            if minutes is not None:
                message += " Would you like me to prepare a study plan for today?"
            else:
                message += " Tell me how many minutes you have today and I can prepare a plan preview."
            store, key = self._conversation_store(identity)
            if store is not None:
                stage = "plan_offer_store"
                offer_ttl = getattr(self.agent, "confirmation_ttl_seconds", 300)
                conversation = await store.get(key, student_id=identity.student_id)
                if conversation.pending_operation is None:
                    conversation.pending_plan_offer = PendingStudyPlanOffer(
                        student_id=identity.student_id, available_minutes=self._available_minutes(text),
                        study_date=today, expires_at=now + timedelta(seconds=offer_ttl),
                    )
                    await store.save(key, conversation)
            return AgentResponse(status="tool_result", tool_status="success", intent="generate_study_plan", message=message[:1200])
        except Exception as exc:
            logger.error("smart_prioritization_failed stage=%s error_type=%s", stage, type(exc).__name__)
            return AgentResponse(status="unavailable", message="I couldn't review your academic work right now. Please try again.")

    @staticmethod
    def _available_minutes(text: str) -> int | None:
        match = re.search(r"\b(\d{1,3})\s*(hours?|hrs?|minutes?|mins?)\b", text, re.I)
        words = {"half an hour": 30, "half hour": 30, "one hour": 60, "an hour": 60,
                 "two hours": 120, "three hours": 180, "four hours": 240}
        if match:
            value, unit = int(match.group(1)), match.group(2).casefold()
            result = value * 60 if unit.startswith(("hour", "hr")) else value
            return result if 1 <= result <= 1440 else None
        return next((minutes for phrase, minutes in words.items() if phrase in text.casefold()), None)

    async def _memory_control_command(self, text: str, identity: AgentIdentityContext) -> AgentResponse | None:
        normalized = " ".join(text.strip().rstrip("?.! ").split())
        command = normalized.casefold()
        if command in {"memory", "memory view", "show memory", "show my preferences",
                       "what do you remember about me", "what have you remembered about me",
                       "what are my saved preferences", "show what you remember"}:
            return await self._view_memory(identity)
        if not re.match(r"^memory(?:\s|$)", normalized, re.I):
            return None
        match = re.fullmatch(r"memory\s+delete\s+([A-Za-z0-9_-]{1,64})", normalized, re.I)
        if match:
            return await self._delete_memory(identity, match.group(1))
        match = re.fullmatch(
            r"memory\s+correct\s+([A-Za-z0-9_-]{1,64})\s+(value|subject|duration_minutes)\s*=\s*(.{1,500})",
            normalized, re.I,
        )
        if match:
            return await self._correct_memory(identity, match.group(1), match.group(2).casefold(), match.group(3).strip())
        return AgentResponse(
            status="clarification",
            message=("Memory commands: MEMORY; MEMORY DELETE <id>; "
                     "MEMORY CORRECT <id> value=<text>; subject=<registered subject>; "
                     "or duration_minutes=<20-90>.").replace("; subject=", "\nMEMORY CORRECT <id> subject=").replace("; or duration_minutes=", "\nMEMORY CORRECT <id> duration_minutes="),
            clarification_needed=True,
        )

    async def _study_session_command(self, text: str, identity: AgentIdentityContext) -> AgentResponse | None:
        clean = " ".join(text.split())
        if re.search(r"\b(?:study\s+)?sessions?\b", clean, re.I) and re.match(
            r"^(?:show|list|view|what\s+are|what's|whats)\b", clean, re.I
        ):
            context = await self._session_context(identity)
            if isinstance(context, AgentResponse):
                return context
            now = self._agent_now()
            zone = ZoneInfo(context.timezone)
            study_date, date_error = self._session_date(clean, now.astimezone(zone).date(), default_today=True)
            if date_error:
                return AgentResponse(status="clarification", message=date_error, clarification_needed=True)
            output = await self._dispatch_session_list(identity, study_date, study_date)
            if isinstance(output, AgentResponse):
                return output
            return AgentResponse(
                status="tool_result", intent="view_study_sessions", tool_name="view_study_sessions",
                message=self._format_session_list(output["sessions"], output["timezone"]),
                action_ready=True, tool_status="success", result_data=output,
            )

        is_skip = bool(re.search(r"\bskip\b", clean, re.I) and re.search(r"\bsessions?\b", clean, re.I))
        is_complete = bool(re.search(r"\b(?:completed|finished|finish|complete|done)\b", clean, re.I)
                           and re.search(r"\bsessions?\b", clean, re.I))
        if not is_skip and not is_complete:
            return None
        state = "skipped" if is_skip else "completed"
        duration = None
        if is_complete:
            duration_match = re.search(r"\b(?:in|for)\s+(\d{1,4})\s*(?:minutes?|mins?)\b", clean, re.I)
            if duration_match:
                duration = int(duration_match.group(1))
                if not 0 <= duration <= 1440:
                    return AgentResponse(status="clarification", message="Actual study time must be from 0 to 1440 minutes.", clarification_needed=True)
        context = await self._session_context(identity)
        if isinstance(context, AgentResponse):
            return context
        now = self._agent_now()
        zone = ZoneInfo(context.timezone)
        today = now.astimezone(zone).date()
        requested_date, date_error = self._session_date(clean, today, default_today=True)
        if date_error:
            return AgentResponse(status="clarification", message=date_error, clarification_needed=True)
        if is_skip and not re.search(r"\b(?:today|tomorrow|yesterday|\d{4}-\d{2}-\d{2})\b", clean, re.I):
            from_date, to_date = today, today + timedelta(days=30)
        else:
            from_date = to_date = requested_date
        output = await self._dispatch_session_list(identity, from_date, to_date)
        if isinstance(output, AgentResponse):
            return output
        candidates = [StudySessionItem.model_validate_json(json.dumps(item)) for item in output["sessions"]
                      if item.get("state") in {"pending", "in_progress"}]
        if is_skip:
            candidates = [item for item in candidates if item.starts_at >= now]
        subjects = self._session_subjects_in_text(clean, context.subjects)
        if len(subjects) > 1:
            return AgentResponse(status="clarification", message="Which subject's study session do you mean?", clarification_needed=True)
        if subjects:
            candidates = [item for item in candidates if item.subject and item.subject.casefold() == subjects[0].casefold()]
        target_time = self._session_time_in_text(clean)
        if target_time is not None:
            candidates = [item for item in candidates
                          if (item.starts_at.astimezone(zone).hour, item.starts_at.astimezone(zone).minute) == target_time]
        activity_matches = [item for item in candidates
                            if re.search(rf"(?<!\w){re.escape(item.activity)}(?!\w)", clean, re.I)]
        if activity_matches:
            candidates = activity_matches
        if is_skip and candidates:
            earliest = min(item.starts_at for item in candidates)
            candidates = [item for item in candidates if item.starts_at == earliest]
        if not candidates:
            return AgentResponse(status="clarification", message="I couldn't find a matching scheduled study session. Ask to view your sessions and name the subject, activity, or scheduled time.", clarification_needed=True)
        if len(candidates) > 1:
            details = "\n".join(self._session_label(item, zone) for item in candidates[:5])
            return AgentResponse(status="clarification", message=("I found multiple matching sessions. Which one do you mean?\n" + details)[:4096], clarification_needed=True)
        selected = candidates[0]
        args = StudySessionUpdateArgs(
            period=selected.period, start_date=selected.start_date,
            plan_version=selected.plan_version, state_version=selected.state_version,
            session_id=selected.session_id, new_state=state,
            actual_completed_minutes=duration,
        )
        return await self._prepare_session_confirmation(identity, selected, args, zone)

    async def _session_context(self, identity: AgentIdentityContext):
        if not identity.verified or not identity.student_id:
            return AgentResponse(status="unauthorized", message="A verified student identity is required to view or update study sessions.")
        provider = getattr(self.agent, "context_provider", None)
        if provider is None:
            return AgentResponse(status="unavailable", message="Study session context is unavailable right now.")
        try:
            context = StudentAgentContext.model_validate(await provider.get_context(identity.student_id))
        except Exception:
            return AgentResponse(status="unavailable", message="Study session context is unavailable right now.")
        if context.student_id != identity.student_id:
            return AgentResponse(status="unauthorized", message="Study session context could not be authorized.")
        return context

    async def _dispatch_session_list(self, identity, from_date, to_date):
        try:
            result = await self.agent.dispatcher.dispatch(
                "view_study_sessions",
                StudySessionListArgs(from_date=from_date, to_date=to_date).model_dump(mode="json"),
                execution_context=ToolExecutionContext(
                    student_id=identity.student_id or "", verified=identity.verified,
                    request_id="view-sessions-" + uuid4().hex,
                ),
                now=self._agent_now(),
            )
        except ToolDispatchError:
            return AgentResponse(status="unavailable", message="Study session viewing is unavailable right now.")
        if result.output.status != "success":
            return AgentResponse(status="unavailable", message="Study session viewing is unavailable right now.")
        return {"timezone": result.output.timezone,
                "sessions": [item.model_dump(mode="json") for item in result.output.sessions],
                "message": result.output.message}

    async def _prepare_session_confirmation(self, identity, session: StudySessionItem,
                                            args: StudySessionUpdateArgs, zone: ZoneInfo) -> AgentResponse:
        store, key = self._conversation_store(identity)
        if store is None or key is None:
            return AgentResponse(status="unavailable", message="I can't safely save a session confirmation right now.")
        try:
            memory = await store.get(key, student_id=identity.student_id)
            if memory.pending_operation or memory.pending_memory_request:
                return AgentResponse(status="clarification", message="Please finish or cancel the existing confirmed operation before changing a study session.", clarification_needed=True)
            definition = self.agent.dispatcher.registry.get("update_study_session")
            if definition is None or not definition.mutating or definition.handler is None:
                return AgentResponse(status="unavailable", message="Study session updates are unavailable right now.")
            now = self._agent_now()
            confirmation_id = uuid4().hex
            operation_id = uuid4().hex
            expires_at = now + timedelta(seconds=getattr(self.agent, "confirmation_ttl_seconds", 300))
            memory.student_id = identity.student_id
            memory.pending_operation = PendingAgentOperation(
                tool_name="update_study_session",
                arguments=args.model_dump(mode="json"),
                student_id=identity.student_id,
                confirmation_id=confirmation_id,
                operation_id=operation_id,
                expires_at=expires_at,
            )
            await store.save(key, memory)
        except Exception:
            return AgentResponse(status="unavailable", message="I couldn't prepare the session confirmation. Please try again.")
        action = "complete" if args.new_state == "completed" else "skip"
        details = {
            "action": action,
            "session": session.activity,
            "subject": session.subject or "Unassigned subject",
            "scheduled": session.starts_at.astimezone(zone).strftime("%a %d %b at %H:%M"),
        }
        if args.actual_completed_minutes is not None:
            details["actual minutes"] = args.actual_completed_minutes
        response = AgentResponse(
            status="confirmation_required", intent="update_study_session", tool_name="update_study_session",
            message="Review this session update, then reply CONFIRM to save it or CANCEL to discard it.",
            action_ready=True, confirmation_id=confirmation_id, confirmation_arguments=details,
        )
        return self._format_agent_response(response)

    @staticmethod
    def _session_date(text: str, today: date, *, default_today: bool) -> tuple[date | None, str | None]:
        explicit = re.search(r"\b(20\d{2}-\d{2}-\d{2})\b", text)
        if explicit:
            try:
                return date.fromisoformat(explicit.group(1)), None
            except ValueError:
                return None, "Please use a valid calendar date for the study session."
        if re.search(r"\byesterday\b", text, re.I):
            return today - timedelta(days=1), None
        if re.search(r"\btomorrow\b", text, re.I):
            return today + timedelta(days=1), None
        if re.search(r"\btoday\b", text, re.I) or default_today:
            return today, None
        return None, "Which date should I use for the study session?"

    @staticmethod
    def _session_time_in_text(text: str) -> tuple[int, int] | None:
        match = re.search(r"\b(1[0-2]|0?[1-9])(?::([0-5]\d))?\s*(a\.?m\.?|p\.?m\.?)\b", text, re.I)
        if match:
            hour = int(match.group(1)) % 12
            if match.group(3).casefold().startswith("p"):
                hour += 12
            return hour, int(match.group(2) or 0)
        match = re.search(r"\b([01]?\d|2[0-3]):([0-5]\d)\b", text)
        return (int(match.group(1)), int(match.group(2))) if match else None

    @staticmethod
    def _session_subjects_in_text(text: str, subjects: list[str]) -> list[str]:
        exact = [subject for subject in subjects
                 if re.search(rf"(?<!\w){re.escape(subject)}(?!\w)", text, re.I)]
        if exact:
            return exact
        return [subject for subject in subjects
                if any(re.search(rf"\b{abbreviation}\b", text, re.I)
                       and AcademicIntentClassifier._subject_context_matches(subject, abbreviation)
                       for abbreviation in SUBJECT_ABBREVIATIONS)]

    @staticmethod
    def _session_label(session: StudySessionItem, zone: ZoneInfo) -> str:
        starts = session.starts_at.astimezone(zone)
        subject = session.subject or "Unassigned subject"
        return f"- {starts.strftime('%a %d %b %H:%M')}: {session.activity} ({subject})"

    @classmethod
    def _format_session_list(cls, sessions: list[dict], timezone_name: str) -> str:
        if not sessions:
            return "You don't have any scheduled study sessions for that date."
        try:
            zone = ZoneInfo(timezone_name)
        except Exception:
            zone = timezone.utc
        lines = ["Your study sessions:"]
        for row in sessions[:30]:
            try:
                item = StudySessionItem.model_validate_json(json.dumps(row))
            except Exception:
                continue
            starts = item.starts_at.astimezone(zone)
            subject = item.subject or "Unassigned subject"
            duration = f"{item.planned_duration_minutes} min estimated"
            if item.actual_completed_minutes is not None:
                duration += f", {item.actual_completed_minutes} min actual"
            lines.append(f"- {starts.strftime('%H:%M')}: {item.activity} ({subject}), {duration}, {item.state.replace('_', ' ')}")
        return "\n".join(lines)[:4096]

    async def _prepare_memory_request(self, text: str, identity: AgentIdentityContext) -> AgentResponse:
        if not identity.verified or not identity.student_id:
            return AgentResponse(status="unauthorized", message="A verified student identity is required to save a preference.")
        if self.memory is None:
            return AgentResponse(status="unavailable", message="Saved learning preferences are unavailable right now.")
        try:
            kind, value, raw_subject, duration = self._parse_memory_request(text)
        except ValueError as exc:
            return AgentResponse(status="clarification", message=str(exc), clarification_needed=True)
        subject = None
        if raw_subject is not None:
            try:
                subject = await self._authorized_subject(identity, raw_subject)
            except LookupError:
                return AgentResponse(status="clarification", message="I couldn't match that subject to your verified profile. Please use one of your registered subjects.", clarification_needed=True)
            except Exception:
                return AgentResponse(status="unavailable", message="Authorized student context is temporarily unavailable.")
        store, key = self._conversation_store(identity)
        if store is None or key is None:
            return AgentResponse(status="unavailable", message="I can't safely save a confirmation for that preference right now.")
        try:
            conversation = await store.get(key, student_id=identity.student_id)
            if conversation.pending_operation is not None:
                return AgentResponse(status="clarification", message="Please finish or cancel the existing confirmed operation before requesting another saved preference.", clarification_needed=True)
            if conversation.pending_memory_request is not None:
                return AgentResponse(status="clarification", message="There is already a learning preference awaiting confirmation. Reply CONFIRM or CANCEL first.", clarification_needed=True)
            expires_at = self._agent_now() + timedelta(seconds=getattr(self.agent, "confirmation_ttl_seconds", 300))
            source_subject = subject.casefold() if subject else str(duration)
            conversation.student_id = identity.student_id
            conversation.pending_memory_request = PendingStudentMemory(
                student_id=identity.student_id, kind=kind, value=value, subject=subject,
                duration_minutes=duration,
                source_reference=f"explicit_student:{kind}:{source_subject}",
                expires_at=expires_at,
            )
            await store.save(key, conversation)
        except Exception:
            return AgentResponse(status="unavailable", message="I couldn't save the preference confirmation. Please try again.")
        detail = self._memory_description(kind, subject, duration)
        return AgentResponse(
            status="confirmation_required", intent="save_learning_preference", tool_name="remember_preference",
            message=f"I can remember: {detail}. Reply CONFIRM to save it, or CANCEL to discard it.",
            action_ready=True, confirmation_arguments={"preference": detail},
        )

    async def _resolve_pending_memory(self, identity: AgentIdentityContext, command: str) -> AgentResponse | None:
        if not identity.verified or not identity.student_id:
            return None
        store, key = self._conversation_store(identity)
        if store is None or key is None:
            return None
        try:
            conversation = await store.get(key, student_id=identity.student_id)
            pending = conversation.pending_memory_request
            if pending is None:
                return None
            if pending.student_id != identity.student_id:
                conversation.pending_memory_request = None
                await store.save(key, conversation)
                return AgentResponse(status="unauthorized", message="That preference confirmation does not belong to the verified student.")
            if command == "cancel":
                conversation.pending_memory_request = None
                await store.save(key, conversation)
                return AgentResponse(status="deterministic", intent="save_learning_preference", message="The learning preference was not saved.")
            now = self._agent_now()
            if pending.expires_at <= now:
                conversation.pending_memory_request = None
                await store.save(key, conversation)
                return AgentResponse(status="clarification", intent="save_learning_preference", message="That preference confirmation expired. Please submit the request again.", clarification_needed=True)
            if pending.subject is not None:
                try:
                    authorized_subject = await self._authorized_subject(identity, pending.subject)
                except LookupError:
                    conversation.pending_memory_request = None
                    await store.save(key, conversation)
                    return AgentResponse(status="clarification", intent="save_learning_preference", message="That subject is no longer available in your verified profile. Please submit the preference again with a registered subject.", clarification_needed=True)
                if authorized_subject != pending.subject:
                    return AgentResponse(status="unavailable", message="The subject profile changed while the preference was awaiting confirmation. Please try again.")
            value = StudentMemoryCreate(
                kind=pending.kind, value=pending.value, subject=pending.subject,
                duration_minutes=pending.duration_minutes, provenance="explicit_student",
                source_reference=pending.source_reference,
            )
            # Repository uniqueness on owner + canonical source reference makes a
            # repeated confirmation safe, including after a worker restart.
            await self.memory.remember(identity.student_id, value)
            conversation.pending_memory_request = None
            await store.save(key, conversation)
            description = self._memory_description(pending.kind, pending.subject, pending.duration_minutes)
            return AgentResponse(status="tool_result", intent="save_learning_preference",
                tool_name="remember_preference", message=f"Remembered: {description}.",
                action_ready=True, tool_status="success",
                result_data={"kind": pending.kind, "subject": pending.subject,
                             "duration_minutes": pending.duration_minutes})
        except Exception:
            # Keep the pending confirmation when persistence is uncertain so the
            # same canonical idempotency key can safely recover on a later retry.
            return AgentResponse(status="unavailable", message="I couldn't save that preference right now. The confirmation is still available to retry.")

    async def _authorized_subject(self, identity: AgentIdentityContext, raw_subject: str) -> str:
        provider = getattr(self.agent, "context_provider", None)
        if provider is None:
            raise RuntimeError("authorized context is unavailable")
        context = StudentAgentContext.model_validate(await provider.get_context(identity.student_id))
        if context.student_id != identity.student_id:
            raise PermissionError("student context authorization failed")
        clean = raw_subject.strip()
        matches = [subject for subject in context.subjects if subject.casefold() == clean.casefold()]
        abbreviation = clean.upper()
        if not matches and abbreviation in SUBJECT_ABBREVIATIONS:
            matches = [subject for subject in context.subjects
                       if AcademicIntentClassifier._subject_context_matches(subject, abbreviation)]
        if len(matches) != 1:
            raise LookupError("subject is missing or ambiguous")
        return matches[0]

    @staticmethod
    def _parse_memory_request(text: str):
        clean = text.strip().rstrip(".!? ")
        match = re.fullmatch(
            r"(?:please\s+)?remember(?:\s+that)?\s+(?P<subject>.+?)\s+is\s+(?:a\s+)?(?:difficult|hard|challenging)\s+subject\s+for\s+me",
            clean, re.I,
        )
        if match:
            subject = match.group("subject").strip()
            return "difficult_subject", "Student-declared difficult subject", subject, None
        match = re.fullmatch(
            r"(?:please\s+)?remember(?:\s+that)?\s+i\s+prefer\s+(?P<minutes>\d{1,4})[- ]minute(?:[- ]long)?\s+(?:study\s+)?sessions?",
            clean, re.I,
        )
        if match:
            minutes = int(match.group("minutes"))
            if not 20 <= minutes <= 90:
                raise ValueError("Preferred study sessions must be between 20 and 90 minutes.")
            return "preferred_study_duration", f"Prefers {minutes}-minute study sessions", None, minutes
        match = re.fullmatch(
            r"(?:please\s+)?remember(?:\s+that)?\s+i\s+prefer\s+studying\s+(?P<subject>.+?)\s+first",
            clean, re.I,
        )
        if match:
            subject = match.group("subject").strip()
            return "subject_preference", f"Prefers studying {subject} first", subject, None
        raise ValueError("I can save an explicitly stated difficult subject, preferred study duration (20–90 minutes), or subject to study first.")

    @staticmethod
    def _memory_description(kind: str, subject: str | None, duration: int | None) -> str:
        if kind == "difficult_subject":
            return f"{subject} is a difficult subject for you"
        if kind == "preferred_study_duration":
            return f"you prefer {duration}-minute study sessions"
        return f"you prefer studying {subject} first"

    def _conversation_store(self, identity: AgentIdentityContext):
        store = getattr(self.agent, "memory_store", None)
        key_method = getattr(self.agent, "_memory_key", None)
        if store is None or not callable(key_method) or not identity.student_id:
            return None, None
        return store, key_method(identity)

    def _agent_now(self) -> datetime:
        clock = getattr(self.agent, "clock", None)
        now = clock() if callable(clock) else datetime.now(timezone.utc)
        if now.tzinfo is None or now.utcoffset() is None:
            raise ValueError("confirmation clock must be timezone-aware")
        return now.astimezone(timezone.utc)

    async def _cached_response(self, identity, source_message_id):
        store = getattr(self.agent, "memory_store", None)
        memory_key = getattr(self.agent, "_memory_key", None)
        if not source_message_id or store is None or memory_key is None:
            return None
        memory = await store.get(memory_key(identity), student_id=identity.student_id)
        receipt = next((item for item in memory.processed_messages if item.get("message_id") == source_message_id), None)
        return AgentResponse.model_validate(receipt.get("response")) if receipt else None

    async def _remember_control_response(self, identity, source_message_id, response):
        store = getattr(self.agent, "memory_store", None)
        memory_key = getattr(self.agent, "_memory_key", None)
        if not source_message_id or store is None or memory_key is None:
            return response
        key = memory_key(identity)
        memory = await store.get(key, student_id=identity.student_id)
        memory.student_id = identity.student_id
        memory.updated_at = datetime.now(timezone.utc)
        memory.processed_messages = [
            item for item in memory.processed_messages
            if item.get("message_id") != source_message_id
        ]
        memory.processed_messages.append({
            "message_id": source_message_id,
            "response": response.model_dump(mode="json", exclude={"result_data"}),
            "created_at": memory.updated_at.isoformat(),
        })
        memory.processed_messages = memory.processed_messages[-12:]
        await store.save(key, memory)
        return response

    @classmethod
    def _format_agent_response(cls, response):
        if response.status == "confirmation_required" and response.confirmation_arguments is not None:
            if response.tool_name in {"generate_study_plan", "reschedule_study_plan"} and response.result_data:
                return response.model_copy(update={
                    "message": cls._format_study_plan(response.result_data, confirmation_required=True)
                })
            if response.tool_name == "update_study_session":
                args = response.confirmation_arguments
                action = "complete" if args.get("action") == "complete" else "skip"
                subject = args.get("subject")
                subject_text = f" ({subject})" if subject else ""
                message = f"I can {action} “{args.get('session') or 'study session'}”{subject_text}"
                if args.get("scheduled"):
                    message += f", scheduled for {args['scheduled']}"
                message += "."
                if args.get("actual minutes") is not None:
                    message += f" I’ll record {args['actual minutes']} minutes of actual study time."
                message += " Reply CONFIRM or say “go ahead” to save it, or CANCEL to discard it."
                return response.model_copy(update={
                    "message": message[:4096]
                })
            return response.model_copy(update={"message": cls._format_confirmation(response)})
        if response.status in {"error", "unavailable"}:
            if response.message in {"tool_execution_failed", "tool_timeout", "account_scope_unavailable", "feature_unavailable"} or re.search(r"\b[a-z]+_[a-z_]+\b", response.message):
                friendly = "I couldn't complete that request right now. Please try again."
                if response.message == "tool_timeout":
                    friendly = "That took too long. Please try again."
                elif response.message == "account_scope_unavailable":
                    friendly = "I couldn't verify the account for that request. Please try again later."
                return response.model_copy(update={"message": friendly})
        if response.status != "tool_result" or not response.result_data:
            return response
        data = response.result_data
        if response.tool_name in {"generate_study_plan", "reschedule_study_plan"}:
            return response.model_copy(update={"message": cls._format_study_plan(data, confirmation_required=False)})
        if response.tool_name == "update_study_session":
            return response.model_copy(update={"message": cls._format_session_update(data)})
        items = data.get("items") if isinstance(data, dict) else None
        if response.tool_name in {"list_tasks", "view_assignments", "view_exams"} and isinstance(items, list):
            labels = {"list_tasks": "your tasks", "view_assignments": "your assignments", "view_exams": "your upcoming exams"}
            lines = [cls._format_record_item(item) for item in items[:20] if isinstance(item, dict)]
            message = ("Here are " + labels.get(response.tool_name or "", "your academic items") + ":\n" + "\n".join(lines)) if lines else "I couldn't find any matching academic items."
            return response.model_copy(update={"message": message[:4096]})
        progress = data.get("progress") if isinstance(data, dict) else None
        if isinstance(progress, dict):
            completion = progress.get("completion_rate_percent")
            completion_text = "not enough due-date data" if completion is None else f"{completion:.0f}%"
            period = {"daily": "today", "weekly": "this week", "monthly": "this month"}.get(progress.get("period"), "this period")
            planned = cls._human_duration(progress.get("planned_study_minutes")) or "0 min"
            actual = progress.get("actual_logged_study_minutes")
            actual_text = "no actual study time logged" if actual is None else f"{cls._human_duration(actual)} of study time logged"
            message = (f"Your progress for {period}: {progress.get('completed_tasks', 0)} tasks and "
                       f"{progress.get('completed_assignments', 0)} assignments completed. Completion rate: {completion_text}. "
                       f"You have {planned} of study sessions planned; {actual_text}.")
            return response.model_copy(update={"message": message[:4096]})
        return response

    @classmethod
    def _format_confirmation(cls, response):
        args = response.confirmation_arguments or {}
        tool = response.tool_name or ""
        if tool == "remember_preference":
            return response.message
        action = {
            "create_task": "add this task", "add_assignment": "add this assignment", "add_exam": "add this exam",
            "update_task": "update this task", "update_assignment": "update this assignment", "update_exam": "update this exam",
            "complete_task": "mark this work complete", "delete_task": "delete this task", "delete_exam": "delete this exam",
            "set_reminder": "set this reminder", "update_study_preferences": "update your study preference",
        }.get(tool, "make this change")
        if tool == "add_assignment":
            message = "Here's the assignment I'm about to add:"
        else:
            message = f"Got it! Here's what I'm about to {action}:"
        details = []
        for key in ("title", "name", "subject", "reference", "due_date", "exam_date", "due_time", "exam_time",
                    "estimated_study_minutes", "estimated_preparation_minutes", "duration_minutes", "priority",
                    "preference", "value", "reminder_at"):
            value = args.get(key)
            if value is None or value == "":
                continue
            if key.endswith("_id") or (key == "reference" and re.fullmatch(r"[0-9a-fA-F]{24}|[0-9a-fA-F]{32,}", str(value))):
                continue
            label = {
                "title": "Title", "name": "Title", "subject": "Subject", "reference": "For",
                "due_date": "Due", "exam_date": "Date", "due_time": "Due time", "exam_time": "Time",
                "estimated_study_minutes": "Estimated study time", "estimated_preparation_minutes": "Preparation time",
                "duration_minutes": "Duration", "priority": "Priority", "preference": "Preference",
                "value": "New value", "reminder_at": "Reminder",
            }.get(key, key.replace("_", " ").capitalize())
            if key in {"due_date", "exam_date"}:
                value = cls._human_date(value)
            elif key in {"estimated_study_minutes", "estimated_preparation_minutes", "duration_minutes"}:
                value = cls._human_duration(value) or value
            elif key == "priority":
                value = str(value).capitalize()
            elif key in {"due_time", "exam_time"}:
                value = str(value)[:5]
            details.append(f"• {label}: {value}")
        if details:
            message += "\n" + "\n".join(details)
        message += "\nDoes everything look right? Reply CONFIRM or say “go ahead” to save it, or CANCEL to discard it."
        return message[:4096]

    @classmethod
    def _format_session_update(cls, data: dict) -> str:
        session = data.get("session") if isinstance(data, dict) else None
        if not isinstance(session, dict):
            return str(data.get("message", "Study session updated."))[:480]
        try:
            item = StudySessionItem.model_validate_json(json.dumps(session))
            zone = ZoneInfo(str(data.get("timezone") or "UTC"))
            starts = item.starts_at.astimezone(zone)
        except Exception:
            return str(data.get("message", "Study session updated."))[:480]
        state = "completed" if item.state == "completed" else "skipped" if item.state == "skipped" else item.state
        detail = f"{item.activity} ({item.subject or 'Unassigned subject'}) on {starts.strftime('%a %d %b at %H:%M')} was marked {state}."
        if item.actual_completed_minutes is not None:
            detail += f" Actual study time recorded: {item.actual_completed_minutes} minutes."
        return detail[:480]

    @staticmethod
    def _format_study_plan(data, *, confirmation_required: bool) -> str:
        """Render the validated proposed or saved schedule without changing it."""
        if not isinstance(data, dict):
            return "The study plan response was unavailable."
        lines = [str(data.get("message") or "Study plan details:")]
        sessions = data.get("sessions")
        if isinstance(sessions, list) and sessions:
            try:
                zone = ZoneInfo(str(data.get("timezone") or "UTC"))
            except Exception:
                zone = timezone.utc
            lines.append("Proposed schedule:" if confirmation_required else "Confirmed schedule:")
            for session in sessions[:20]:
                if not isinstance(session, dict):
                    continue
                try:
                    start = datetime.fromisoformat(str(session["starts_at"]))
                    if start.tzinfo is None or start.utcoffset() is None:
                        continue
                    start = start.astimezone(zone)
                    minutes = int(session["duration_minutes"])
                    finish = start + timedelta(minutes=minutes)
                except (KeyError, TypeError, ValueError):
                    continue
                activity = str(session.get("activity") or "Study session")[:200]
                subject = str(session.get("subject") or "Unassigned subject")[:120]
                estimate = " (estimated)" if session.get("duration_is_estimated", True) else ""
                lines.append(
                    f"- {start.strftime('%a %d %b, %H:%M')}–{finish.strftime('%H:%M')} {start.tzname() or ''}: "
                    f"{activity} | {subject} | {minutes} min{estimate}"
                )
            if len(sessions) > 20:
                lines.append(f"- Plus {len(sessions) - 20} more session(s).")
        unscheduled = data.get("unscheduled")
        if isinstance(unscheduled, list) and unscheduled:
            lines.append("Unscheduled work:")
            reason_labels = {
                "missing_duration_estimate": "no duration estimate is recorded",
                "insufficient_available_time": "does not fit in the available study time",
                "outside_plan_window": "does not fit in the plan window",
            }
            for item in unscheduled[:20]:
                if not isinstance(item, dict):
                    continue
                title = str(item.get("source_title") or "Academic work")[:200]
                subject = item.get("subject") or "unassigned subject"
                reason = reason_labels.get(str(item.get("reason")), "could not be scheduled")
                remaining = item.get("remaining_minutes")
                tail = f" ({remaining} min remain)" if isinstance(remaining, int) else ""
                lines.append(f"- {title} | {subject}: {reason}{tail}.")
            if len(unscheduled) > 20:
                lines.append(f"- Plus {len(unscheduled) - 20} more item(s).")
        if confirmation_required:
            lines.append("Reply CONFIRM to save this exact plan, or CANCEL to discard it.")
        return "\n".join(lines)[:4096]

    async def _deterministic_read_command(self, text, identity):
        command = " ".join(text.casefold().split()).strip("?.! ")
        if command in {"what do i need to finish today", "what should i finish today", "what is due today", "what's due today"}:
            context = await self._session_context(identity)
            if isinstance(context, AgentResponse):
                return context
            today = self._agent_now().astimezone(ZoneInfo(context.timezone)).date()
            results = []
            for name, arguments in (
                ("list_tasks", TaskListArgs(status="open", due_from=today, due_to=today)),
                ("view_assignments", AssignmentListArgs(status="open", due_from=today, due_to=today)),
            ):
                try:
                    result = await self.agent.dispatcher.dispatch(
                        name, arguments.model_dump(mode="json"),
                        execution_context=ToolExecutionContext(
                            student_id=identity.student_id, verified=True,
                            request_id="today-work-" + uuid4().hex,
                        ), now=self._agent_now(),
                    )
                except ToolDispatchError:
                    return AgentResponse(status="unavailable", message="I couldn't load today's academic work right now. Please try again.")
                if result.output.status != "success":
                    return AgentResponse(status="unavailable", message="I couldn't load today's academic work right now. Please try again.")
                results.extend(getattr(result.output, "items", []))
            if not results:
                message = f"You don't have any open tasks or assignments due today ({today.strftime('%d %B %Y')})."
            else:
                lines = [self._format_record_item(item) for item in results[:20]]
                message = f"Here's what you have due today ({today.strftime('%d %B %Y')}):\n" + "\n".join(lines)
            return AgentResponse(status="tool_result", intent="list_tasks", message=message[:1200],
                                 action_ready=True, tool_status="success")
        selected = {
            "tasks": ("list_tasks", TaskListArgs(status="open")),
            "show tasks": ("list_tasks", TaskListArgs(status="open")),
            "list tasks": ("list_tasks", TaskListArgs(status="open")),
            "assignments": ("view_assignments", AssignmentListArgs(status="open")),
            "show assignments": ("view_assignments", AssignmentListArgs(status="open")),
            "exams": ("view_exams", ExamListArgs(period="upcoming")),
            "show exams": ("view_exams", ExamListArgs(period="upcoming")),
            "progress": ("view_progress", ProgressArgs(period="weekly")),
            "weekly progress": ("view_progress", ProgressArgs(period="weekly")),
            "daily progress": ("view_progress", ProgressArgs(period="daily")),
            "monthly progress": ("view_progress", ProgressArgs(period="monthly")),
            "reminders": ("view_reminders", ReminderListArgs(status="upcoming")),
            "show reminders": ("view_reminders", ReminderListArgs(status="upcoming")),
            "do i have any exams coming up": ("view_exams", ExamListArgs(period="upcoming")),
            "what exams do i have coming up": ("view_exams", ExamListArgs(period="upcoming")),
            "any exams coming up": ("view_exams", ExamListArgs(period="upcoming")),
            "how am i doing this week": ("view_progress", ProgressArgs(period="weekly")),
            "how is my progress this week": ("view_progress", ProgressArgs(period="weekly")),
        }.get(command)
        if selected is None:
            return None
        name, arguments = selected
        try:
            result = await self.agent.dispatcher.dispatch(
                name,
                arguments.model_dump(mode="json"),
                execution_context=ToolExecutionContext(
                    student_id=identity.student_id,
                    verified=True,
                    request_id="whatsapp-read-" + identity.scope_key[-32:],
                ),
            )
        except ToolDispatchError:
            return AgentResponse(status="unavailable", tool_name=name, message="That academic view is unavailable right now.")
        output = result.output
        if output.status != "success":
            status = "unavailable" if output.status == "unavailable" else "error"
            return AgentResponse(status=status, tool_name=name, message=output.message, tool_status=output.status)
        return AgentResponse(
            status="tool_result", tool_name=name,
            message=self._format_read_result(name, output),
            action_ready=True, tool_status="success",
        )

    @staticmethod
    def _format_read_result(name, output):
        items = getattr(output, "items", None)
        if items is not None:
            if not items:
                labels = {"list_tasks": "tasks", "view_assignments": "assignments", "view_exams": "exams", "view_reminders": "reminders"}
                return f"You don't have any {labels.get(name, 'records')} in that view."
            lines = [WhatsAppAcademicAgentService._format_record_item(item) for item in items[:20]]
            headings = {"list_tasks": "Here are your tasks:", "view_assignments": "Here are your assignments:",
                        "view_exams": "Here are your upcoming exams:", "view_reminders": "Here are your reminders:"}
            return (headings.get(name, "Here are your academic items:") + "\n" + "\n".join(lines))[:480]
        progress = getattr(output, "progress", None)
        if progress is not None:
            completion = "not enough due-date data" if progress.completion_rate_percent is None else f"{progress.completion_rate_percent:.0f}%"
            actual = "not logged" if progress.actual_logged_study_minutes is None else f"{progress.actual_logged_study_minutes} minutes"
            period = {"daily": "today", "weekly": "this week", "monthly": "this month"}.get(progress.period, "this period")
            planned = WhatsAppAcademicAgentService._human_duration(progress.planned_study_minutes) or "0 min"
            actual_minutes = progress.actual_logged_study_minutes
            actual = "no actual study time logged" if actual_minutes is None else f"{WhatsAppAcademicAgentService._human_duration(actual_minutes)} of study time logged"
            return (f"Your progress for {period}: {progress.completed_tasks} tasks and "
                    f"{progress.completed_assignments} assignments completed. Completion rate: {completion}. "
                    f"You have {planned} of study sessions planned; {actual}.")
        return output.message[:480]

    @staticmethod
    def _human_date(value) -> str:
        if isinstance(value, str):
            try:
                value = date.fromisoformat(value[:10])
            except ValueError:
                return value
        return value.strftime("%d %B %Y") if isinstance(value, date) else str(value)

    @staticmethod
    def _human_duration(minutes) -> str | None:
        if not isinstance(minutes, int) or isinstance(minutes, bool) or minutes < 0:
            return None
        hours, remaining = divmod(minutes, 60)
        pieces = []
        if hours:
            pieces.append(f"{hours} hour" + ("s" if hours != 1 else ""))
        if remaining:
            pieces.append(f"{remaining} min")
        return " ".join(pieces) or "0 min"

    @classmethod
    def _format_record_item(cls, item) -> str:
        def get(name, default=None):
            return item.get(name, default) if isinstance(item, dict) else getattr(item, name, default)

        title = get("title") or get("name") or "Academic item"
        parts = [str(title)]
        if get("subject"):
            parts.append(str(get("subject")))
        due = get("due_date") or get("exam_date")
        if due:
            detail = f"Due {cls._human_date(due)}" if get("due_date") else f"Exam {cls._human_date(due)}"
            exact_time = get("exam_time") or get("due_time")
            if exact_time:
                rendered_time = exact_time.strftime("%H:%M") if hasattr(exact_time, "strftime") else str(exact_time)[:5]
                detail += f" at {rendered_time} {get('timezone') or 'local time'}"
            parts.append(detail)
        status = get("status") or get("preparation_status")
        if status:
            labels = {"pending": "to do", "not_started": "not started", "in_progress": "in progress", "completed": "completed", "ready": "ready"}
            parts.append(labels.get(str(status), str(status).replace("_", " ")))
        duration = get("estimated_study_minutes") or get("estimated_preparation_minutes")
        rendered_duration = cls._human_duration(duration)
        if rendered_duration:
            parts.append(f"about {rendered_duration}")
        priority = get("priority")
        if priority:
            parts.append(f"{str(priority).capitalize()} priority")
        return "• " + " · ".join(parts)

    async def _view_memory(self, identity):
        if self.memory is None:
            return AgentResponse(status="unavailable", message="Saved learning preferences are unavailable right now.")
        entries = await self.memory.retrieve(identity.student_id, limit=8)
        if not entries:
            return AgentResponse(status="tool_result", message="There are no saved learning preferences yet.", tool_status="success")
        lines = []
        for item in entries:
            if item.kind == "preferred_study_duration" and item.duration_minutes is not None:
                detail = f"preferred study duration: {item.duration_minutes} minutes"
            elif item.subject:
                detail = f"{item.kind.replace('_', ' ')}: {item.subject}"
            else:
                detail = f"{item.kind.replace('_', ' ')}: {item.value}"
            lines.append(f"• {detail} (ID {item.memory_id})")
        return AgentResponse(status="tool_result", message=("Saved learning preferences:\n" + "\n".join(lines))[:480], tool_status="success")

    async def _delete_memory(self, identity, memory_id):
        if self.memory is None:
            return AgentResponse(status="unavailable", message="Saved learning preferences are unavailable right now.")
        deleted = await self.memory.delete(identity.student_id, memory_id)
        return AgentResponse(status="tool_result", message="Saved preference deleted." if deleted else "That saved preference was not found.", tool_status="success" if deleted else "failed")

    async def _correct_memory(self, identity, memory_id, field, raw_value):
        if self.memory is None:
            return AgentResponse(status="unavailable", message="Saved learning preferences are unavailable right now.")
        entries = await self.memory.retrieve(identity.student_id, limit=self.memory.maximum_entries)
        entry = next((item for item in entries if item.memory_id == memory_id), None)
        if entry is None:
            return AgentResponse(status="error", message="That saved preference was not found.")
        if field == "subject":
            if entry.kind not in {"subject_preference", "difficult_subject"}:
                return AgentResponse(status="clarification", message="The subject field can only be corrected for a subject preference or difficult-subject memory.", clarification_needed=True)
            try:
                value = await self._authorized_subject(identity, raw_value)
            except LookupError:
                return AgentResponse(status="clarification", message="Choose a subject from your verified student profile.", clarification_needed=True)
            except Exception:
                return AgentResponse(status="unavailable", message="Authorized student context is temporarily unavailable.")
        elif field == "duration_minutes":
            if entry.kind != "preferred_study_duration":
                return AgentResponse(status="clarification", message="duration_minutes can only be corrected for a preferred study duration memory.", clarification_needed=True)
            if not raw_value.isdecimal() or not 20 <= int(raw_value) <= 90:
                return AgentResponse(status="clarification", message="Preferred study duration must be a whole number from 20 to 90 minutes.", clarification_needed=True)
            value = int(raw_value)
        else:
            value = raw_value
        await self.memory.correct(identity.student_id, memory_id, expected_version=entry.state_version, changes={field: value})
        return AgentResponse(
            status="tool_result", message=f"Saved preference corrected: {field.replace('_', ' ')} updated.",
            tool_status="success",
        )

    async def _show_recommendations(self, identity):
        recommendations = getattr(self.agent, "recommendation_service", None)
        if recommendations is None:
            return AgentResponse(status="unavailable", message="Personalized recommendations are unavailable right now.")
        items = await recommendations.generate(identity.student_id, limit=5)
        if not items:
            return AgentResponse(status="tool_result", message="There are no current recommendations.", tool_status="success")
        await self._save_recommendation_choices(identity, items)
        lines = [f"• {item.suggested_action}" for item in items]
        return AgentResponse(status="tool_result", message=("Based on your recorded academic work, you could:\n" + "\n".join(lines))[:480], tool_status="success")

    async def _save_recommendation_choices(self, identity, items):
        store, key = self._conversation_store(identity)
        if store is None or key is None:
            return
        try:
            memory = await store.get(key, student_id=identity.student_id)
            memory.student_id = identity.student_id
            memory.last_recommendation_ids = [item.recommendation_id for item in items[:5]]
            memory.updated_at = self._agent_now()
            await store.save(key, memory)
        except Exception:
            return

    async def _dismiss_unambiguous_recommendation(self, identity):
        service = getattr(self.agent, "recommendation_service", None)
        if service is None:
            return AgentResponse(status="unavailable", message="Recommendation feedback is unavailable right now.")
        items = await service.generate(identity.student_id, limit=5)
        if not items:
            return AgentResponse(status="clarification", message="There isn’t a current recommendation to dismiss.", clarification_needed=True)
        if len(items) != 1:
            await self._save_recommendation_choices(identity, items)
            choices = "\n".join(f"{index}. {item.suggested_action}" for index, item in enumerate(items[:5], 1))
            return AgentResponse(status="clarification", message=(
                "I found a few recommendations. Which one would you like me to dismiss? You can say “the first one” or “the second one.”\n" + choices
            )[:1200], clarification_needed=True)
        return await self._feedback(identity, items[0].recommendation_id, "dismissed", None)

    async def _dismiss_recommendation_choice(self, identity, index):
        if index is None:
            return None
        store, key = self._conversation_store(identity)
        service = getattr(self.agent, "recommendation_service", None)
        if store is None or key is None or service is None:
            return None
        memory = await store.get(key, student_id=identity.student_id)
        if index >= len(memory.last_recommendation_ids):
            return AgentResponse(status="clarification", message="That recommendation choice is no longer available. Ask to see your current recommendations again.", clarification_needed=True)
        recommendation_id = memory.last_recommendation_ids[index]
        current = await service.generate(identity.student_id, limit=100)
        if not any(item.recommendation_id == recommendation_id for item in current):
            return AgentResponse(status="clarification", message="That recommendation is no longer current. Ask to see your recommendations again.", clarification_needed=True)
        return await self._feedback(identity, recommendation_id, "dismissed", None)

    @staticmethod
    def _recommendation_choice_index(text: str) -> int | None:
        clean = " ".join(text.casefold().strip().rstrip(".!? ").split())
        match = re.fullmatch(r"(?:the\s+)?(first|second|third|fourth|fifth|[1-5](?:st|nd|rd|th)?)\s+(?:recommendation|one)", clean)
        if not match:
            return None
        word = match.group(1)
        if word.isdigit() or word[:-2].isdigit():
            return int(word.rstrip("stndrh")) - 1
        return {"first": 0, "second": 1, "third": 2, "fourth": 3, "fifth": 4}[word]

    @staticmethod
    def _is_recommendation_dismissal(text: str) -> bool:
        clean = " ".join(text.casefold().strip().rstrip(".!? ").split())
        return clean in {
            "i don't want to follow that recommendation", "i do not want to follow that recommendation",
            "don't follow that recommendation", "dismiss that recommendation", "skip that recommendation",
        }

    @staticmethod
    def _natural_confirmation(text: str) -> str | None:
        clean = " ".join((text or "").casefold().strip().rstrip(".!? ").split())
        if clean in {"yes, save it", "yes save it", "go ahead", "go ahead and save it", "yes, go ahead", "yes go ahead", "please save it"}:
            return "CONFIRM"
        if clean in {"no, cancel that", "no cancel that", "actually, never mind", "actually never mind", "never mind", "forget it", "don't save it", "do not save it"}:
            return "CANCEL"
        return None

    async def _feedback(self, identity, recommendation_id, action, correction):
        service = getattr(self.agent, "recommendation_service", None)
        if service is None:
            return AgentResponse(status="unavailable", message="Recommendation feedback is unavailable right now.")
        current = await service.feedback_repository.get(identity.student_id, recommendation_id)
        value = RecommendationFeedbackInput(
            recommendation_id=recommendation_id,
            action=action,
            correction=correction,
            expected_version=current.state_version if current else None,
        )
        await service.feedback(identity, value)
        message = {
            "accepted": "Recommendation marked as accepted. No academic task was marked complete.",
            "dismissed": "Recommendation dismissed.",
            "corrected": "Recommendation assumption recorded.",
        }[action]
        return AgentResponse(status="tool_result", message=message, tool_status="success")
