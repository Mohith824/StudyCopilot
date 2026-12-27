"""Internal, provider-neutral academic agent orchestration."""

import asyncio
from contextvars import ContextVar
import hashlib
import json
from contextlib import asynccontextmanager
import re
from datetime import date, datetime, timedelta, timezone
from typing import Protocol
from uuid import uuid4
from zoneinfo import ZoneInfo

from pydantic import BaseModel, ValidationError

from app.ai.intent_classifier import AcademicIntentClassifier, COMMANDS, SUBJECT_ABBREVIATIONS
from app.ai.tool_registry import (
    INTENT_TOOL_MAP,
    ToolConfirmationGrant,
    ToolDispatchError,
    ToolDispatcher,
    ToolExecutionContext,
    confirmation_expiration,
)
from app.schemas.ai_agent import (
    AgentConversationMemory,
    AgentIdentityContext,
    AgentResponse,
    AgentTurn,
    AcademicContextRecord,
    PendingAgentOperation,
    StudentAgentContext,
)
from app.schemas.ai_intent import AcademicIntent, AcademicIntentResult

_SOURCE_MESSAGE_ID: ContextVar[str | None] = ContextVar("agent_source_message_id", default=None)


class AgentContextProvider(Protocol):
    async def get_context(self, student_id: str) -> StudentAgentContext: ...


class AgentMemoryStore(Protocol):
    async def get(self, scope_key: str, *, student_id: str | None) -> AgentConversationMemory: ...
    async def save(self, scope_key: str, memory: AgentConversationMemory) -> None: ...


class InMemoryAgentMemoryStore:
    """Bounded local memory for tests and internal use; no private text history is retained."""

    def __init__(self, *, turn_limit: int = 6, ttl_seconds: int = 86_400, max_conversations: int = 10_000):
        if not 1 <= turn_limit <= 12 or ttl_seconds < 1 or max_conversations < 1:
            raise ValueError("invalid agent memory bounds")
        self.turn_limit = turn_limit
        self.ttl_seconds = ttl_seconds
        self.max_conversations = max_conversations
        self._items: dict[str, AgentConversationMemory] = {}
        self._lock = asyncio.Lock()

    async def get(self, scope_key: str, *, student_id: str | None) -> AgentConversationMemory:
        now = datetime.now(timezone.utc)
        async with self._lock:
            memory = self._items.get(scope_key)
            if memory is None or memory.updated_at + timedelta(seconds=self.ttl_seconds) <= now:
                return AgentConversationMemory(student_id=student_id, updated_at=now)
            if memory.student_id != student_id:
                # A scope-key collision or identity change must discard prior context.
                return AgentConversationMemory(student_id=student_id, updated_at=now)
            return memory.model_copy(deep=True)

    async def save(self, scope_key: str, memory: AgentConversationMemory) -> None:
        async with self._lock:
            bounded = memory.model_copy(deep=True)
            bounded.turns = bounded.turns[-self.turn_limit :]
            if scope_key not in self._items and len(self._items) >= self.max_conversations:
                oldest_key = min(self._items, key=lambda key: self._items[key].updated_at)
                self._items.pop(oldest_key, None)
            self._items[scope_key] = bounded


class AgentOrchestrator:
    """Routes classification results through verified context and explicit tool contracts."""

    def __init__(
        self,
        classifier: AcademicIntentClassifier,
        dispatcher: ToolDispatcher,
        *,
        context_provider: AgentContextProvider | None = None,
        memory_store: AgentMemoryStore | None = None,
        request_timeout_seconds: float = 15.0,
        confirmation_ttl_seconds: int = 300,
        clock=None,
    ):
        if request_timeout_seconds <= 0 or confirmation_ttl_seconds < 1:
            raise ValueError("agent deadlines must be positive")
        self.classifier = classifier
        self.dispatcher = dispatcher
        self.context_provider = context_provider
        self.memory_store = memory_store or InMemoryAgentMemoryStore()
        self.request_timeout_seconds = request_timeout_seconds
        self.confirmation_ttl_seconds = confirmation_ttl_seconds
        self.clock = clock or (lambda: datetime.now(timezone.utc))
        self._scope_locks: dict[str, tuple[asyncio.Lock, int]] = {}
        self._scope_locks_guard = asyncio.Lock()

    async def handle(
        self,
        text: str,
        *,
        identity: AgentIdentityContext,
        synthetic_input: bool = False,
        source_message_id: str | None = None,
        external_data_authorized: bool = False,
    ) -> AgentResponse:
        async with self._lock_for_identity(identity):
            token = _SOURCE_MESSAGE_ID.set(source_message_id)
            try:
                return await self._handle_unlocked(
                    text, identity=identity, synthetic_input=synthetic_input,
                    external_data_authorized=external_data_authorized,
                )
            finally:
                _SOURCE_MESSAGE_ID.reset(token)

    @asynccontextmanager
    async def _lock_for_identity(self, identity: AgentIdentityContext):
        key = self._memory_key(identity)
        async with self._scope_locks_guard:
            current = self._scope_locks.get(key)
            lock, references = current if current is not None else (asyncio.Lock(), 0)
            self._scope_locks[key] = (lock, references + 1)
        acquired = False
        try:
            await lock.acquire()
            acquired = True
            yield
        finally:
            if acquired:
                lock.release()
            async with self._scope_locks_guard:
                current = self._scope_locks.get(key)
                if current is not None and current[0] is lock:
                    if current[1] <= 1:
                        self._scope_locks.pop(key, None)
                    else:
                        self._scope_locks[key] = (lock, current[1] - 1)

    async def _handle_unlocked(
        self,
        text: str,
        *,
        identity: AgentIdentityContext,
        synthetic_input: bool,
        external_data_authorized: bool,
    ) -> AgentResponse:
        now = self.clock()
        if now.tzinfo is None or now.utcoffset() is None:
            return self._response("error", "Agent clock must be timezone-aware.")
        now = now.astimezone(timezone.utc)
        memory = await self.memory_store.get(
            self._memory_key(identity), student_id=identity.student_id if identity.verified else None
        ) if identity.verified else AgentConversationMemory(updated_at=now)
        source_message_id = _SOURCE_MESSAGE_ID.get()
        if source_message_id and identity.verified:
            receipt = next(
                (item for item in memory.processed_messages if item.get("message_id") == source_message_id),
                None,
            )
            if receipt is not None:
                try:
                    return AgentResponse.model_validate(receipt.get("response"))
                except ValidationError:
                    # A malformed legacy receipt is ignored; current operation
                    # and ownership checks still govern all later processing.
                    pass
        command = self._command(text)
        if command is not None:
            response = await self._handle_command(command, identity, memory, now)
            await self._remember(identity, memory, response, now)
            return response

        if not identity.verified or not identity.student_id:
            return self._response(
                "unauthorized",
                "A verified student identity is required for academic records and actions.",
            )

        context: StudentAgentContext | None = None
        if identity.verified:
            if self.context_provider is not None:
                try:
                    context = await asyncio.wait_for(
                        self.context_provider.get_context(identity.student_id or ""),
                        timeout=self.request_timeout_seconds,
                    )
                    context = StudentAgentContext.model_validate(context)
                except Exception:
                    return self._response("unavailable", "Authorized student context is temporarily unavailable.")
                if context.student_id != identity.student_id:
                    return self._response("unauthorized", "Student context authorization failed.")
        if (
            identity.verified
            and memory.pending_operation is not None
            and memory.pending_operation.confirmation_id is None
            and memory.pending_operation.student_id == identity.student_id
        ):
            resumed = await self._resume_clarification(
                text, memory, identity, context, now
            )
            if resumed is not None:
                await self._remember(identity, memory, resumed, now)
                return resumed
        try:
            result = await asyncio.wait_for(
                self.classifier.classify(
                    text,
                    # No profile fields, including timezone or subjects, are sent to an LLM.
                    student_timezone="UTC",
                    synthetic_input=synthetic_input,
                    external_data_authorized=external_data_authorized,
                    reference_now=now,
                ),
                timeout=self.request_timeout_seconds,
            )
        except asyncio.TimeoutError:
            return self._response("unavailable", "Intent classification timed out.")
        except Exception:
            return self._response("unavailable", "Intent classification is temporarily unavailable.")

        if result.provider_error_category:
            response = self._response("unavailable", "Intent classification is temporarily unavailable.")
            await self._remember(identity, memory, response, now, result)
            return response
        if result.intent == AcademicIntent.UNKNOWN and result.fallback_message:
            response = self._response("unavailable", result.fallback_message[:400])
            await self._remember(identity, memory, response, now, result)
            return response
        if context is not None:
            result = AcademicIntentClassifier._resolve_explicit_subject_abbreviation(
                text, result, context.subjects
            )
            if result.intent != AcademicIntent.CLARIFICATION_REQUIRED:
                local_now = now.astimezone(ZoneInfo(context.timezone))
                relative = AcademicIntentClassifier._resolve_relative_date(text, local_now)
                result = AcademicIntentClassifier._apply_relative_date(
                    result, relative, context.timezone
                )
        if result.intent == AcademicIntent.CLARIFICATION_REQUIRED:
            response = AgentResponse(
                status="clarification", intent=result.intent.value,
                message=result.clarification_question or "Could you clarify your request?",
                action_ready=False, clarification_needed=True,
                missing_information=result.missing_required_information,
                context_required_information=result.context_required_information,
            )
            await self._remember(identity, memory, response, now, result)
            return response

        tool_name = INTENT_TOOL_MAP.get(result.intent)
        if tool_name is None:
            response = AgentResponse(
                status="classified", intent=result.intent.value,
                message="The request was classified. No academic operation was performed.",
                action_ready=result.action_ready,
                clarification_needed=result.clarification_needed,
                missing_information=result.missing_required_information,
                context_required_information=result.context_required_information,
            )
            await self._remember(identity, memory, response, now, result)
            return response

        if result.intent in {AcademicIntent.ADD_ASSIGNMENT, AcademicIntent.ADD_EXAM}:
            subject = result.entities.subject
            if subject and not self._subject_was_supplied(text, subject):
                response = AgentResponse(
                    status="clarification", intent=result.intent.value, tool_name=tool_name,
                    message="Please confirm the subject for this academic item.",
                    action_ready=False, clarification_needed=True,
                    missing_information=["subject"],
                )
                await self._remember(identity, memory, response, now, result)
                return response

        if not identity.verified or not identity.student_id:
            response = AgentResponse(
                status="unauthorized", intent=result.intent.value, tool_name=tool_name,
                message="A verified student identity is required for academic records or actions.",
            )
            await self._remember(identity, memory, response, now, result)
            return response

        definition = self.dispatcher.registry.get(tool_name)
        if definition is None:
            return self._response("error", "The requested tool is not registered.", intent=result.intent.value, tool_name=tool_name)
        if definition.handler is None:
            response = AgentResponse(
                status="unavailable", intent=result.intent.value, tool_name=tool_name,
                message="This academic feature is not implemented yet.",
                action_ready=False, context_required_information=result.context_required_information,
                tool_status="unavailable",
            )
            await self._remember(identity, memory, response, now, result)
            return response

        if (
            result.intent == AcademicIntent.GENERATE_STUDY_PLAN
            and (context is None or not context.subjects)
            and not result.entities.subject
        ):
            response = AgentResponse(
                status="unavailable", intent=result.intent.value, tool_name=tool_name,
                message="Verified student subject context is unavailable, so I can't prepare a personalized plan yet.",
                action_ready=False,
                context_required_information=["authorized_student_subjects"],
            )
            await self._remember(identity, memory, response, now, result)
            return response

        args, reference_issue = self._build_arguments(result, context, memory, now, text)
        if reference_issue is not None:
            memory.pending_operation = PendingAgentOperation(
                tool_name=tool_name, arguments=args, missing_fields=["reference"],
                student_id=identity.student_id,
                expires_at=now + timedelta(seconds=self.confirmation_ttl_seconds),
            )
            response = AgentResponse(
                status="clarification", intent=result.intent.value, tool_name=tool_name,
                message=reference_issue, action_ready=False, clarification_needed=True,
                missing_information=["record_reference"],
            )
            await self._remember(identity, memory, response, now, result)
            return response
        try:
            validated = self._validate_input(definition.input_model, args)
        except ValidationError as exc:
            missing = self._safe_missing_fields(exc)
            response = AgentResponse(
                status="clarification", intent=result.intent.value, tool_name=tool_name,
                message=self._question_for_fields(missing), action_ready=False,
                clarification_needed=True, missing_information=missing,
                context_required_information=result.context_required_information,
            )
            memory.pending_operation = PendingAgentOperation(
                tool_name=tool_name, arguments=args, missing_fields=missing,
                student_id=identity.student_id,
                expires_at=now + timedelta(seconds=self.confirmation_ttl_seconds),
            )
            await self._remember(identity, memory, response, now, result)
            return response

        confirmation: ToolConfirmationGrant | None = None
        if definition.mutating:
            preview_payload = None
            preview_data = None
            if definition.preview_handler is not None:
                preview = await self.dispatcher.preview(
                    tool_name, validated.model_dump(mode="json"),
                    execution_context=ToolExecutionContext(
                        student_id=identity.student_id, verified=True, request_id=uuid4().hex,
                    ),
                )
                if preview.output.status != "success":
                    response = AgentResponse(
                        status="unavailable" if preview.output.status == "unavailable" else "error",
                        intent=result.intent.value, tool_name=tool_name,
                        message=preview.output.message, action_ready=False,
                        tool_status=preview.output.status,
                    )
                    await self._remember(identity, memory, response, now, result)
                    return response
                preview_payload = preview.trusted_payload
                preview_data = preview.output.model_dump(mode="json")
            grant = self.dispatcher.issue_confirmation(
                definition, validated, student_id=identity.student_id,
                expires_at=confirmation_expiration(now, self.confirmation_ttl_seconds),
            )
            confirmation_id = uuid4().hex
            memory.pending_operation = PendingAgentOperation(
                tool_name=tool_name,
                arguments=validated.model_dump(mode="json"),
                student_id=identity.student_id,
                confirmation_id=confirmation_id,
                operation_id=confirmation_id,
                expires_at=grant.expires_at,
                preview_payload=preview_payload,
            )
            response = AgentResponse(
                status="confirmation_required", intent=result.intent.value,
                tool_name=tool_name,
                message="Review the exact operation arguments below, then send CONFIRM before the operation expires.",
                action_ready=True, confirmation_id=confirmation_id,
                confirmation_arguments=validated.model_dump(mode="json", exclude_none=True),
                result_data=preview_data,
            )
            await self._remember(identity, memory, response, now, result)
            return response

        response = await self._execute(
            tool_name, validated.model_dump(mode="json"), identity, None, now, result.intent
        )
        if response.tool_status == "success" and tool_name in {
            "complete_task", "update_task", "delete_task", "reschedule_study_plan", "set_reminder"
        } and args.get("reference"):
            memory.last_referenced_task = str(args["reference"])
        await self._remember(identity, memory, response, now, result)
        return response

    async def _handle_command(
        self,
        command: str,
        identity: AgentIdentityContext,
        memory: AgentConversationMemory,
        now: datetime,
    ) -> AgentResponse:
        if command == "HELP":
            return AgentResponse(status="deterministic", intent="help", message="Send an academic request. Student records and changes require verified identity; mutations require confirmation.")
        if command in {"STOP", "START"}:
            return AgentResponse(status="deterministic", intent="help", message=f"{command} remains a deterministic command. This internal agent did not change messaging preferences.")
        if command == "REGISTER":
            return AgentResponse(status="deterministic", intent="unknown", message="REGISTER is reserved for the existing registration workflow. No registration action was performed here.")
        if command == "CANCEL" or command == "RESTART":
            if memory.pending_operation is not None and identity.verified and memory.pending_operation.student_id == identity.student_id:
                memory.pending_operation = None
            return AgentResponse(status="deterministic", intent="unknown", message=f"{command} is a deterministic command. No AI call or academic operation was performed.")
        if command != "CONFIRM":
            return AgentResponse(status="deterministic", intent="unknown", message="Command handled deterministically.")
        pending = memory.pending_operation
        if not identity.verified or not identity.student_id:
            return self._response("unauthorized", "A verified student identity is required to confirm an operation.")
        if pending is None or not pending.confirmation_id:
            return self._response("clarification", "There is no pending operation to confirm.", clarification_needed=True)
        if pending.student_id != identity.student_id:
            memory.pending_operation = None
            return self._response("unauthorized", "This confirmation does not belong to the verified student.")
        if pending.expires_at <= now:
            memory.pending_operation = None
            return self._response("clarification", "The confirmation expired. Please submit the request again.", clarification_needed=True)
        definition = self.dispatcher.registry.get(pending.tool_name)
        if definition is None:
            memory.pending_operation = None
            return self._response("error", "The pending tool is no longer registered.")
        try:
            validated = self._validate_input(definition.input_model, pending.arguments)
        except ValidationError:
            memory.pending_operation = None
            return self._response("error", "The stored confirmation arguments are no longer valid.")
        grant = self.dispatcher.issue_confirmation(
            definition, validated, student_id=identity.student_id, expires_at=pending.expires_at
        )
        memory.pending_operation = None
        response = await self._execute(
            pending.tool_name, validated.model_dump(mode="json"), identity, grant, now, None,
            operation_id=pending.operation_id or pending.confirmation_id,
            confirmation_payload=pending.preview_payload,
        )
        if response.status == "error":
            memory.pending_operation = pending
        if response.tool_status == "success" and pending.arguments.get("reference"):
            memory.last_referenced_task = str(pending.arguments["reference"])
        return response

    async def _execute(
        self,
        tool_name: str,
        arguments: dict[str, object],
        identity: AgentIdentityContext,
        grant: ToolConfirmationGrant | None,
        now: datetime,
        intent: AcademicIntent | None,
        *,
        operation_id: str | None = None,
        confirmation_payload: dict[str, object] | None = None,
    ) -> AgentResponse:
        try:
            result = await self.dispatcher.dispatch(
                tool_name, arguments,
                execution_context=ToolExecutionContext(
                    student_id=identity.student_id or "", verified=identity.verified,
                    request_id=operation_id or uuid4().hex,
                    confirmation_payload=confirmation_payload,
                ),
                confirmation=grant,
                now=now,
            )
        except ToolDispatchError as exc:
            if exc.code == "unknown_tool":
                return self._response("error", "The requested tool is not registered.", intent=intent.value if intent else None, tool_name=tool_name)
            return self._response("error", "Tool arguments were rejected.", intent=intent.value if intent else None, tool_name=tool_name)
        output = result.output
        if output.status == "success":
            status = "tool_result"
        elif output.status == "unavailable":
            status = "unavailable"
        elif output.status == "denied":
            status = "unauthorized"
        else:
            status = "error"
        # Only output from a validated tool result can be described as success.
        return AgentResponse(
            status=status, intent=intent.value if intent else None, tool_name=tool_name,
            message=output.message, action_ready=output.status == "success",
            tool_status=output.status,
            result_data=output.model_dump(mode="json"),
        )

    def _build_arguments(
        self,
        result: AcademicIntentResult,
        context: StudentAgentContext | None,
        memory: AgentConversationMemory,
        now: datetime,
        text: str,
    ) -> tuple[dict[str, object], str | None]:
        e = result.entities
        intent = result.intent
        if intent == AcademicIntent.CREATE_TASK:
            args = {
                "title": e.task_title, "subject": e.subject, "due_date": e.deadline_date,
                "due_time": e.deadline_time, "estimated_study_minutes": e.duration_minutes,
                "priority": e.priority or "medium",
            }
        elif intent == AcademicIntent.LIST_TASKS:
            args = {
                "status": e.record_status or "all", "subject": e.subject,
                "due_from": e.deadline_date, "due_to": e.deadline_date,
                "time_filter": "overdue" if "overdue" in text.casefold() else (
                    "upcoming" if "upcoming" in text.casefold() else "all"
                ),
            }
        elif intent == AcademicIntent.UPDATE_TASK:
            reference, issue = self._resolve_reference(e.task_reference or e.task_title, context.tasks if context else [], memory.last_referenced_task)
            args = {
                "reference": reference, "title": e.task_title, "subject": e.subject,
                "due_date": e.deadline_date, "due_time": e.deadline_time,
                "estimated_study_minutes": e.duration_minutes, "priority": e.priority,
            }
            if issue:
                return args, issue
        elif intent in {AcademicIntent.COMPLETE_TASK, AcademicIntent.DELETE_TASK}:
            reference, issue = self._resolve_reference(e.task_reference or e.task_title, context.tasks if context else [], memory.last_referenced_task)
            args = {"reference": reference}
            if issue:
                return args, issue
        elif intent == AcademicIntent.ADD_ASSIGNMENT:
            args = {
                "title": e.assignment_title, "subject": e.subject,
                "description": None, "due_date": e.deadline_date,
                "due_time": e.deadline_time,
                "estimated_study_minutes": e.duration_minutes,
                "priority": e.priority or "medium",
            }
        elif intent == AcademicIntent.VIEW_ASSIGNMENTS:
            args = {
                "status": e.record_status or "all", "subject": e.subject,
                "due_from": e.deadline_date, "due_to": e.deadline_date,
                "time_filter": "overdue" if "overdue" in text.casefold() else (
                    "upcoming" if "upcoming" in text.casefold() else "all"
                ),
            }
        elif intent == AcademicIntent.UPDATE_ASSIGNMENT:
            reference, issue = self._resolve_assignment_reference(
                e.assignment_reference or e.task_reference,
                context.assignments if context else [],
                context.subjects if context else [],
            )
            args = {
                "reference": reference, "title": e.assignment_title,
                "subject": e.subject, "due_date": e.deadline_date,
                "due_time": e.deadline_time, "estimated_study_minutes": e.duration_minutes,
                "priority": e.priority,
            }
            if issue:
                return args, issue
        elif intent == AcademicIntent.ADD_EXAM:
            args = {
                "name": e.exam_name or e.subject, "subject": e.subject or e.exam_name,
                "exam_date": e.exam_date, "exam_time": e.exam_time,
                "syllabus_topics": e.syllabus_topics or [],
                "estimated_preparation_minutes": e.estimated_preparation_minutes,
                "preparation_status": e.preparation_status or "not_started",
            }
        elif intent == AcademicIntent.VIEW_EXAMS:
            args = {
                "period": e.exam_period or "upcoming", "subject": e.subject,
                "from_date": e.exam_date, "to_date": e.exam_date,
            }
        elif intent == AcademicIntent.UPDATE_EXAM:
            reference, issue = self._resolve_exam_reference(
                e.exam_reference or e.exam_name or e.subject,
                context.exams if context else [],
                context.timezone if context else "UTC",
                now,
            )
            args = {
                "reference": reference,
                "subject": e.subject, "name": e.exam_title,
                "exam_date": e.exam_date, "exam_time": e.exam_time,
                "syllabus_topics": e.syllabus_topics,
                "estimated_preparation_minutes": e.estimated_preparation_minutes,
                "preparation_status": e.preparation_status,
            }
            if issue:
                return args, issue
        elif intent == AcademicIntent.DELETE_EXAM:
            reference, issue = self._resolve_exam_reference(
                e.exam_reference or e.exam_name or e.subject,
                context.exams if context else [],
                context.timezone if context else "UTC",
                now,
            )
            args = {"reference": reference}
            if issue:
                return args, issue
        elif intent == AcademicIntent.GENERATE_STUDY_PLAN:
            subjects = context.subjects if context else []
            if e.subject:
                matches = [subject for subject in subjects if subject.casefold() == e.subject.casefold()]
                if len(matches) != 1:
                    return {}, "I couldn't match that subject to the verified student context. Which profile subject should I use?"
                subjects = matches
            elif subjects:
                explicit = [
                    subject for subject in subjects
                    if subject.casefold() in text.casefold()
                    or any(
                        self._subject_context_matches(subject, abbreviation)
                        and AcademicIntentClassifier._subject_context_signal(
                            text, abbreviation
                        )
                        for abbreviation in SUBJECT_ABBREVIATIONS
                    )
                ]
                if len(explicit) == 1:
                    subjects = explicit
                elif len(explicit) > 1:
                    return {}, "Which profile subject should I include in the study plan?"
            preferences = context.study_preferences.model_dump(exclude_none=True) if context else {}
            local_today = now.astimezone(ZoneInfo(context.timezone if context else "UTC")).date()
            period = "weekly" if any(token in text.casefold() for token in ("week", "weekly", "next seven days")) else "daily"
            args = {
                "available_minutes": e.available_study_minutes or (context.study_preferences.daily_study_minutes if context else None),
                "study_date": e.available_study_date or e.study_date or local_today,
                "subjects": subjects,
                "preferences": {key: str(value) for key, value in preferences.items()},
                "period": period,
                "priority_overrides": e.priority_overrides,
            }
        elif intent == AcademicIntent.RESCHEDULE_STUDY_PLAN:
            local_today = now.astimezone(ZoneInfo(context.timezone if context else "UTC")).date()
            period = "weekly" if any(token in text.casefold() for token in ("week", "weekly", "next seven days")) else "daily"
            args = {
                "study_date": e.study_date or e.available_study_date or local_today,
                "available_minutes": e.available_study_minutes or (context.study_preferences.daily_study_minutes if context else None),
                "period": period,
                "priority_overrides": e.priority_overrides,
            }
        elif intent == AcademicIntent.SET_REMINDER:
            reference, issue = self._resolve_reference(e.task_reference or e.task_title, (context.tasks + context.assignments + context.exams) if context else [], memory.last_referenced_task)
            reminder_at = e.reminder_at
            if reminder_at is None and e.reminder_date is not None and e.reminder_time is not None:
                zone = ZoneInfo(context.timezone if context else "UTC")
                reminder_at = datetime.combine(e.reminder_date, e.reminder_time, zone)
            args = {"reference": reference, "reminder_at": reminder_at}
            if issue:
                return args, issue
        elif intent == AcademicIntent.VIEW_REMINDERS:
            args = {"status": "upcoming"}
        elif intent == AcademicIntent.VIEW_PROGRESS:
            args = {"period": "week"}
        elif intent == AcademicIntent.UPDATE_STUDY_PREFERENCES:
            args = {"preference": e.preference_name, "value": e.preference_value}
        else:
            return {}, "Could you clarify the academic action you want?"
        return args, None

    @staticmethod
    def _resolve_reference(
        raw_reference: str | None,
        records: list[AcademicContextRecord],
        last_reference: str | None,
    ) -> tuple[str | None, str | None]:
        raw = (raw_reference or "").strip()
        generic = raw.casefold() in {"it", "that", "that assignment", "that task", "the assignment", "the task", "the exam"}
        if generic or not raw:
            if last_reference:
                matches = [r for r in records if r.reference.casefold() == last_reference.casefold() or r.title.casefold() == last_reference.casefold()]
                if len(matches) == 1:
                    return matches[0].title, None
            if len(records) == 1:
                return records[0].title, None
            if len(records) > 1:
                return None, "I found more than one matching academic item. Which one do you mean?"
            return None, "I couldn't safely identify the academic item. Please name it."
        if not raw:
            return None, "Please name the academic item you mean."
        matches = [r for r in records if raw.casefold() in {r.reference.casefold(), r.title.casefold()}]
        if len(matches) > 1:
            return None, "I found more than one matching academic item. Which one do you mean?"
        if len(matches) == 1:
            return matches[0].title, None
        return None, "I couldn't match that item in the verified student context. Please identify it by its name."

    @classmethod
    def _resolve_exam_reference(
        cls,
        raw_reference: str | None,
        records: list[AcademicContextRecord],
        timezone_name: str,
        now: datetime,
    ) -> tuple[str | None, str | None]:
        raw = (raw_reference or "").strip()
        folded = raw.casefold()
        if any(token in folded for token in ("today", "tomorrow", "next ")):
            local_now = now.astimezone(ZoneInfo(timezone_name))
            target_date = AcademicIntentClassifier._resolve_relative_date(raw, local_now)
            if isinstance(target_date, date):
                matches = [record for record in records if record.due_date == target_date]
                if len(matches) == 1:
                    return matches[0].title, None
                if len(matches) > 1:
                    return None, "More than one exam is scheduled for that date. Which exam do you mean?"
                return None, "I couldn't find an upcoming exam on that date in the verified student context."
        if folded in {"it", "that", "that exam", "the exam", "this exam"}:
            if len(records) == 1:
                return records[0].title, None
            if len(records) > 1:
                return None, "I found more than one exam. Which one do you mean?"
            return None, "I couldn't identify an exam in the verified student context."
        title_matches = [record for record in records if record.title.casefold() == folded]
        if len(title_matches) == 1:
            return title_matches[0].title, None
        if len(title_matches) > 1:
            return None, "I found more than one matching exam. Which one do you mean?"
        subject_matches = [record for record in records if (record.subject or "").casefold() == folded]
        if len(subject_matches) == 1:
            return subject_matches[0].title, None
        if len(subject_matches) > 1:
            return None, "I found more than one matching exam. Which one do you mean?"
        return None, "I couldn't match that exam in the verified student context. Please identify it by its name."

    @classmethod
    def _resolve_assignment_reference(
        cls,
        raw_reference: str | None,
        records: list[AcademicContextRecord],
        subjects: list[str],
    ) -> tuple[str | None, str | None]:
        raw = (raw_reference or "").strip()
        exact = [record for record in records if raw.casefold() in {
            record.title.casefold(), record.reference.casefold()
        }]
        if len(exact) == 1:
            return exact[0].title, None
        if len(exact) > 1:
            return None, "I found more than one matching assignment. Which one do you mean?"

        matched_subjects = [
            subject for subject in subjects
            if subject.casefold() in raw.casefold()
            or any(
                cls._subject_context_matches(subject, abbreviation)
                and AcademicIntentClassifier._subject_context_signal(raw, abbreviation)
                for abbreviation in SUBJECT_ABBREVIATIONS
            )
        ]
        if matched_subjects:
            candidates = [
                record for record in records
                if record.subject is not None and any(
                    record.subject.casefold() == subject.casefold() for subject in matched_subjects
                )
            ]
        elif raw.casefold() in {"my assignment", "the assignment", "that assignment", "this assignment"}:
            candidates = records
        else:
            candidates = []
        if len(candidates) == 1:
            return candidates[0].title, None
        if len(candidates) > 1:
            return None, "I found more than one matching assignment. Which one do you mean?"
        return None, "I couldn't match that assignment in the verified student context. Please identify it by its name."

    @staticmethod
    def _subject_was_supplied(text: str, subject: str) -> bool:
        if subject.casefold() in text.casefold():
            return True
        return any(
            (
                subject.upper() == abbreviation
                or subject.casefold() == expansion.casefold()
            )
            and (
                expansion.casefold() in text.casefold()
                or AcademicIntentClassifier._subject_context_signal(text, abbreviation)
            )
            for abbreviation, expansion in SUBJECT_ABBREVIATIONS.items()
        )

    @staticmethod
    def _subject_context_matches(subject: str, abbreviation: str) -> bool:
        return AcademicIntentClassifier._subject_context_matches(subject, abbreviation)

    async def _resume_clarification(
        self,
        text: str,
        memory: AgentConversationMemory,
        identity: AgentIdentityContext,
        context: StudentAgentContext | None,
        now: datetime,
    ) -> AgentResponse | None:
        pending = memory.pending_operation
        if pending is None or pending.confirmation_id is not None:
            return None
        if pending.expires_at <= now:
            memory.pending_operation = None
            return self._response("clarification", "That clarification expired. Please submit the request again.", clarification_needed=True)
        if pending.student_id != identity.student_id:
            memory.pending_operation = None
            return self._response("unauthorized", "This pending request does not belong to the verified student.")
        if not pending.missing_fields:
            return self._response(
                "clarification", "Please provide the missing detail before I continue.",
                intent=pending.tool_name, tool_name=pending.tool_name,
                action_ready=False, clarification_needed=True,
                missing_information=pending.missing_fields,
            )
        field = pending.missing_fields[0]
        value = self._parse_clarification_value(field, text, context, now)
        if value is None:
            return self._response(
                "clarification", self._question_for_fields([field]),
                intent=pending.tool_name, tool_name=pending.tool_name,
                action_ready=False, clarification_needed=True,
                missing_information=[field],
            )
        args = dict(pending.arguments)
        args[field] = value
        definition = self.dispatcher.registry.get(pending.tool_name)
        if definition is None or definition.handler is None:
            memory.pending_operation = None
            return self._response("unavailable", "This academic feature is not implemented yet.", tool_status="unavailable")
        try:
            validated = self._validate_input(definition.input_model, args)
        except ValidationError as exc:
            missing = self._safe_missing_fields(exc)
            memory.pending_operation = pending.model_copy(update={
                "arguments": args, "missing_fields": missing,
            })
            return self._response(
                "clarification", self._question_for_fields(missing),
                intent=pending.tool_name, tool_name=pending.tool_name,
                action_ready=False, clarification_needed=True,
                missing_information=missing,
            )
        if definition.mutating:
            preview_payload = None
            preview_data = None
            if definition.preview_handler is not None:
                preview = await self.dispatcher.preview(
                    definition.name, validated.model_dump(mode="json"),
                    execution_context=ToolExecutionContext(
                        student_id=identity.student_id or "", verified=True, request_id=uuid4().hex,
                    ),
                )
                if preview.output.status != "success":
                    return AgentResponse(
                        status="error", intent=pending.tool_name, tool_name=pending.tool_name,
                        message=preview.output.message, action_ready=False, tool_status=preview.output.status,
                    )
                preview_payload = preview.trusted_payload
                preview_data = preview.output.model_dump(mode="json")
            grant = self.dispatcher.issue_confirmation(
                definition, validated, student_id=identity.student_id or "",
                expires_at=confirmation_expiration(now, self.confirmation_ttl_seconds),
            )
            confirmation_id = uuid4().hex
            memory.pending_operation = PendingAgentOperation(
                tool_name=definition.name, arguments=validated.model_dump(mode="json"),
                student_id=identity.student_id, confirmation_id=confirmation_id,
                operation_id=confirmation_id,
                expires_at=grant.expires_at,
                preview_payload=preview_payload,
            )
            return AgentResponse(
                status="confirmation_required", intent=pending.tool_name,
                tool_name=pending.tool_name,
                message="Review the exact operation arguments below, then send CONFIRM before the operation expires.",
                action_ready=True, confirmation_id=confirmation_id,
                confirmation_arguments=validated.model_dump(mode="json", exclude_none=True),
                result_data=preview_data,
            )
        memory.pending_operation = None
        return await self._execute(
            pending.tool_name, validated.model_dump(mode="json"), identity, None, now, None
        )

    @staticmethod
    def _parse_clarification_value(
        field: str,
        text: str,
        context: StudentAgentContext | None,
        now: datetime,
    ) -> object | None:
        clean = text.strip()
        if not clean or len(clean) > 200:
            return None
        if field in {"title", "name", "reference", "subject"}:
            if field == "reference":
                if context is None:
                    return None
                candidates = context.tasks + context.assignments + context.exams + context.study_sessions
                matches = [
                    record for record in candidates
                    if clean.casefold() in {record.title.casefold(), record.reference.casefold()}
                ]
                return matches[0].title if len(matches) == 1 else None
            if field == "subject" and context is not None:
                matches = [subject for subject in context.subjects if subject.casefold() == clean.casefold()]
                if len(matches) == 1:
                    return matches[0]
            return clean
        if field == "preference":
            return clean if clean in {"study_start", "study_end", "language", "daily_study_minutes"} else None
        if field == "priority":
            return clean if clean in {"low", "medium", "high"} else None
        if field == "time_of_day":
            return clean.casefold() if clean.casefold() in {"morning", "afternoon", "evening", "night"} else None
        if field in {"due_date", "exam_date", "study_date", "reminder_date"}:
            try:
                return date.fromisoformat(clean)
            except ValueError:
                zone = ZoneInfo(context.timezone if context else "UTC")
                relative = AcademicIntentClassifier._resolve_relative_date(clean, now.astimezone(zone))
                return relative if isinstance(relative, date) else None
        if field == "available_minutes":
            try:
                return int(clean)
            except ValueError:
                return None
        if field == "exam_time":
            for pattern in ("%H:%M", "%I:%M %p", "%I %p"):
                try:
                    return datetime.strptime(clean, pattern).strftime("%H:%M")
                except ValueError:
                    continue
            return None
        if field == "reminder_at":
            try:
                parsed = datetime.fromisoformat(clean)
            except ValueError:
                return None
            if parsed.tzinfo is None or parsed.utcoffset() is None:
                return None
            return parsed.astimezone(timezone.utc)
        return None

    @staticmethod
    def _validate_input(model: type[BaseModel], args: dict[str, object]) -> BaseModel:
        import json

        return model.model_validate_json(json.dumps(args, default=lambda value: value.isoformat()))

    @staticmethod
    def _safe_missing_fields(exc: ValidationError) -> list[str]:
        fields = []
        for error in exc.errors():
            if error.get("loc"):
                field = str(error["loc"][0])
                if field not in fields:
                    fields.append(field)
        return fields or ["valid_details"]

    @staticmethod
    def _question_for_fields(fields: list[str]) -> str:
        if fields == ["assignment_title"]:
            return "What title should I use for this assignment?"
        if fields == ["exam_date"]:
            return "What date is the exam? An exact time is optional."
        label = ", ".join(field.replace("_", " ") for field in fields[:4])
        return f"Please provide or clarify: {label}."

    async def _remember(
        self,
        identity: AgentIdentityContext,
        memory: AgentConversationMemory,
        response: AgentResponse,
        now: datetime,
        result: AcademicIntentResult | None = None,
    ) -> None:
        if not identity.verified:
            return
        memory.student_id = identity.student_id
        memory.updated_at = now
        memory.turns.append(AgentTurn(
            intent=result.intent.value if result else "deterministic",
            outcome=response.status,
            message=response.message[:400],
            created_at=now,
        ))
        source_message_id = _SOURCE_MESSAGE_ID.get()
        if source_message_id:
            memory.processed_messages = [
                item for item in memory.processed_messages
                if item.get("message_id") != source_message_id
            ]
            memory.processed_messages.append({
                "message_id": source_message_id,
                # Tool result payloads may contain academic details. The WhatsApp
                # adapter formats those on the original pass; only the bounded
                # user-facing response is needed for retry recovery.
                "response": response.model_dump(mode="json", exclude={"result_data"}),
                "created_at": now.isoformat(),
            })
            memory.processed_messages = memory.processed_messages[-12:]
        if response.status == "tool_result" and response.tool_name in {"complete_task", "update_task", "delete_task"}:
            # The memory only stores references previously authorized by context resolution.
            if memory.pending_operation and memory.pending_operation.arguments.get("reference"):
                memory.last_referenced_task = str(memory.pending_operation.arguments["reference"])
        await self.memory_store.save(self._memory_key(identity), memory)

    @staticmethod
    def _memory_key(identity: AgentIdentityContext) -> str:
        identity_pair = json.dumps(
            [identity.scope_key, identity.student_id if identity.verified else None],
            separators=(",", ":"),
        )
        return hashlib.sha256(identity_pair.encode("utf-8")).hexdigest()

    @staticmethod
    def _command(text: str) -> str | None:
        clean = text.strip() if isinstance(text, str) else ""
        command = COMMANDS.get(clean.rstrip("!.? ").upper())
        return command

    @staticmethod
    def _response(status: str, message: str, **kwargs) -> AgentResponse:
        return AgentResponse(status=status, message=message, **kwargs)

