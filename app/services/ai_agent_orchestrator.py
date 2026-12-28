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
    PendingStudyPlanOffer,
    StudentAgentContext,
)
from app.schemas.ai_intent import AcademicIntent, AcademicIntentResult
from app.services.academic_answer_service import AcademicAnswerService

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

    async def prepare_study_plan_preview(
        self, identity: AgentIdentityContext, offer: PendingStudyPlanOffer,
    ) -> AgentResponse:
        """Turn an accepted conversational offer into the normal confirmed preview flow."""
        async with self._lock_for_identity(identity):
            now = self.clock()
            if now.tzinfo is None or now.utcoffset() is None:
                return self._response("error", "The planning clock is unavailable.")
            now = now.astimezone(timezone.utc)
            if not identity.verified or not identity.student_id or offer.student_id != identity.student_id:
                return self._response("unauthorized", "Please verify your account before preparing a study plan.")
            memory = await self.memory_store.get(self._memory_key(identity), student_id=identity.student_id)
            if memory.pending_operation is not None:
                return self._response("clarification", "Please finish or cancel the current confirmed change first.", clarification_needed=True)
            if offer.expires_at <= now:
                memory.pending_plan_offer = None
                await self.memory_store.save(self._memory_key(identity), memory)
                return self._response("clarification", "That study-plan offer expired. Ask me for a fresh recommendation.", clarification_needed=True)
            if self.context_provider is None:
                return self._response("unavailable", "I can't load your study context right now.")
            try:
                context = StudentAgentContext.model_validate(await asyncio.wait_for(
                    self.context_provider.get_context(identity.student_id), timeout=self.request_timeout_seconds,
                ))
            except Exception:
                return self._response("unavailable", "I couldn't load your study context right now. Please try again.")
            if context.student_id != identity.student_id:
                return self._response("unauthorized", "I couldn't verify access to that student account.")
            if not context.subjects:
                return self._response("unavailable", "Your registered subject context is unavailable, so I can't prepare a personalized plan yet.")
            available = offer.available_minutes or context.study_preferences.daily_study_minutes
            if available is None:
                return self._response("clarification", "How many minutes can you study for this plan?", clarification_needed=True)
            tool_name = "generate_study_plan"
            definition = self.dispatcher.registry.get(tool_name)
            if definition is None or definition.handler is None or definition.preview_handler is None:
                return self._response("unavailable", "Study-plan previews are unavailable right now.")
            args = {
                "available_minutes": available,
                "study_date": offer.study_date,
                "subjects": list(context.subjects),
                "preferences": {key: str(value) for key, value in context.study_preferences.model_dump(exclude_none=True).items()},
                "period": offer.period,
                "priority_overrides": {},
            }
            try:
                validated = self._validate_input(definition.input_model, args)
                preview = await asyncio.wait_for(self.dispatcher.preview(
                    tool_name, validated.model_dump(mode="json"),
                    execution_context=ToolExecutionContext(
                        student_id=identity.student_id, verified=True, request_id=uuid4().hex,
                    ),
                ), timeout=self.request_timeout_seconds)
            except Exception:
                return self._response("unavailable", "I couldn't prepare a study plan preview right now. Please try again.")
            if preview.output.status != "success":
                return self._response("unavailable", str(preview.output.message)[:400] or "I couldn't prepare a study plan preview right now. Please try again.")
            expires_at = confirmation_expiration(now, self.confirmation_ttl_seconds)
            confirmation_id = uuid4().hex
            grant = self.dispatcher.issue_confirmation(
                definition, validated, student_id=identity.student_id, expires_at=expires_at,
            )
            memory.pending_plan_offer = None
            memory.pending_operation = PendingAgentOperation(
                tool_name=tool_name, arguments=validated.model_dump(mode="json"),
                student_id=identity.student_id, confirmation_id=confirmation_id,
                operation_id=confirmation_id, preview_payload=preview.trusted_payload,
                expires_at=grant.expires_at,
            )
            response = AgentResponse(
                status="confirmation_required", intent=AcademicIntent.GENERATE_STUDY_PLAN.value,
                tool_name=tool_name,
                message="Review this exact schedule. Reply CONFIRM to save it, or CANCEL to discard it.",
                action_ready=True, confirmation_id=confirmation_id,
                confirmation_arguments=validated.model_dump(mode="json", exclude_none=True),
                result_data=preview.output.model_dump(mode="json"),
            )
            await self._remember(identity, memory, response, now)
            return response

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
        if command is None and memory.pending_operation is not None:
            decision = self._natural_confirmation(text)
            if decision is not None:
                command = decision
        if command is not None:
            response = await self._handle_command(command, identity, memory, now)
            await self._remember(identity, memory, response, now)
            return response

        if not identity.verified or not identity.student_id:
            return self._response(
                "unauthorized",
                "Please verify your account before accessing private academic records or making changes.",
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
                    return self._response("unauthorized", "I couldn't verify access to that student account.")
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
        if identity.verified and context is not None and memory.pending_operation is None:
            followup = await self._contextual_read_followup(text, memory, context, identity, now)
            if followup is not None:
                followup_intent = AcademicIntent(followup.intent) if followup.intent in AcademicIntent._value2member_map_ else None
                await self._remember(identity, memory, followup, now,
                                     AcademicIntentResult(intent=followup_intent) if followup_intent else None)
                return followup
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

        if result.intent == AcademicIntent.ACADEMIC_QUESTION:
            response = await self._answer_academic_question(
                text, memory, identity, synthetic_input=synthetic_input,
                external_data_authorized=external_data_authorized,
            )
            await self._remember(
                identity, memory, response, now, result,
                user_message=text if response.tool_status == "success" else None,
            )
            return response

        if result.intent == AcademicIntent.GREETING:
            response = AgentResponse(
                status="deterministic", intent=result.intent.value,
                message="Hi! I can help with your academic tasks, assignments, exams, study plans, sessions, progress, and study questions. What would you like to work on?",
            )
            await self._remember(identity, memory, response, now, result)
            return response
        if result.intent == AcademicIntent.HELP:
            response = AgentResponse(
                status="deterministic", intent=result.intent.value,
                message="I can help you manage tasks, assignments, exams, reminders, study plans, sessions, progress, and academic questions. Changes are shown for confirmation before they’re saved.",
            )
            await self._remember(identity, memory, response, now, result)
            return response
        if result.intent == AcademicIntent.OUT_OF_SCOPE:
            response = AgentResponse(
                status="deterministic", intent=result.intent.value,
                message="I can help with academic planning and study questions. What would you like to work on?",
            )
            await self._remember(identity, memory, response, now, result)
            return response

        tool_name = INTENT_TOOL_MAP.get(result.intent)
        if tool_name is None:
            message = (
                "I’m not sure what academic action you mean. You can ask about tasks, assignments, exams, study plans, sessions, reminders, progress, or an academic question."
                if result.intent == AcademicIntent.UNKNOWN
                else "I couldn’t identify a supported academic action. Tell me what you’d like to do, and I’ll help if it’s available."
            )
            response = AgentResponse(
                status="classified", intent=result.intent.value,
                message=message,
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
                message="Please verify your account before accessing private academic records or making changes.",
            )
            await self._remember(identity, memory, response, now, result)
            return response

        definition = self.dispatcher.registry.get(tool_name)
        if definition is None:
            return self._response("unavailable", "That feature isn't available right now.", intent=result.intent.value, tool_name=tool_name)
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
            return AgentResponse(status="deterministic", intent="help", message="I can help with tasks, assignments, exams, reminders, study plans, sessions, progress, and academic questions. Changes are shown for confirmation before they’re saved.")
        if command in {"STOP", "START"}:
            return AgentResponse(status="deterministic", intent="help", message=f"{command} remains a deterministic command. This internal agent did not change messaging preferences.")
        if command == "REGISTER":
            return AgentResponse(status="deterministic", intent="unknown", message="REGISTER is reserved for the existing registration workflow. No registration action was performed here.")
        if command == "CANCEL" or command == "RESTART":
            had_pending = bool(memory.pending_operation is not None and identity.verified
                               and memory.pending_operation.student_id == identity.student_id)
            if had_pending:
                memory.pending_operation = None
            if command == "CANCEL":
                message = "No problem, I’ve cancelled that request. Nothing was changed." if had_pending else "There isn’t a pending request to cancel."
            else:
                message = "I’ve cleared the pending request. Nothing was changed." if had_pending else "There isn’t a pending request to restart."
            return AgentResponse(status="deterministic", intent="unknown", message=message)
        if command != "CONFIRM":
            return AgentResponse(status="deterministic", intent="unknown", message="Command handled deterministically.")
        pending = memory.pending_operation
        if not identity.verified or not identity.student_id:
            return self._response("unauthorized", "Please verify your account before confirming a change.")
        if pending is None or not pending.confirmation_id:
            return self._response("clarification", "There’s nothing waiting for confirmation right now.", clarification_needed=True)
        if pending.student_id != identity.student_id:
            memory.pending_operation = None
            return self._response("unauthorized", "This confirmation does not belong to the verified student.")
        if pending.expires_at <= now:
            memory.pending_operation = None
            return self._response("clarification", "That confirmation has expired. Please send the request again if you still want to make the change.", clarification_needed=True)
        definition = self.dispatcher.registry.get(pending.tool_name)
        if definition is None:
            memory.pending_operation = None
            return self._response("unavailable", "That pending request is no longer available. Please submit it again if you still want to continue.")
        try:
            validated = self._validate_input(definition.input_model, pending.arguments)
        except ValidationError:
            memory.pending_operation = None
            return self._response("error", "I couldn't safely verify that confirmation. Nothing was changed; please start the request again.")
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
                return self._response("unavailable", "That feature isn't available right now.", intent=intent.value if intent else None, tool_name=tool_name)
            return self._response("clarification", "I couldn't verify those details. Please check them and try again.", intent=intent.value if intent else None, tool_name=tool_name, clarification_needed=True)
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

    async def _answer_academic_question(
        self,
        question: str,
        memory: AgentConversationMemory,
        identity: AgentIdentityContext,
        *,
        synthetic_input: bool,
        external_data_authorized: bool | None,
    ) -> AgentResponse:
        if not identity.verified or not identity.student_id:
            return self._response("unauthorized", "Please verify your account before asking about private academic records.")
        config = getattr(self.classifier, "config", None)
        if config is not None:
            if not getattr(config, "ai_enabled", False):
                return self._response("unavailable", "Academic answer generation is currently unavailable.")
            if external_data_authorized is True:
                if not (
                    getattr(config, "whatsapp_agent_external_ai_enabled", False)
                    and getattr(config, "ai_api_client_age_eligible", False)
                    and getattr(config, "ai_external_data_reviewed", False)
                ):
                    return self._response("unavailable", "External academic answers are not authorized for this request.")
            elif not synthetic_input and (
                external_data_authorized is False
                or not getattr(config, "ai_test_mode", False)
            ):
                return self._response("unavailable", "External academic answers are not authorized for this request.")
        elif not synthetic_input and external_data_authorized is not True:
            return self._response("unavailable", "External academic answers are not authorized for this request.")

        provider = getattr(self.classifier, "provider", None)
        if provider is None:
            return self._response("unavailable", "Academic answer generation is currently unavailable.")
        context = [
            {"question": turn.user_message, "answer": turn.message}
            for turn in memory.turns
            if turn.intent == AcademicIntent.ACADEMIC_QUESTION.value
            and turn.outcome == "tool_result"
            and turn.user_message
        ][-3:]
        try:
            service = AcademicAnswerService(
                provider,
                max_output_tokens=getattr(config, "ai_max_output_tokens", 512),
            )
            answer = await asyncio.wait_for(
                service.answer(question, conversation_context=context),
                timeout=self.request_timeout_seconds,
            )
        except Exception:
            return self._response("unavailable", "I couldn't generate an academic explanation right now. Please try again shortly.")
        return AgentResponse(
            status="tool_result", intent=AcademicIntent.ACADEMIC_QUESTION.value,
            tool_name="answer_academic_question", message=answer[:2400],
            action_ready=True, tool_status="success",
        )

    async def _contextual_read_followup(self, text, memory, context, identity, now):
        clean = " ".join(text.casefold().strip().rstrip("?.! ").split())
        if not memory.turns:
            return None
        prior = memory.turns[-1]
        if prior.outcome != "tool_result":
            return None
        if clean in {"how much time do i have left", "how much study time do i have left", "how much study time is left today"} and prior.intent in {
            AcademicIntent.GENERATE_STUDY_PLAN.value, AcademicIntent.RESCHEDULE_STUDY_PLAN.value,
            "view_study_sessions",
        }:
            from app.schemas.ai_agent import StudySessionListArgs

            today = now.astimezone(ZoneInfo(context.timezone)).date()
            definition = self.dispatcher.registry.get("view_study_sessions")
            if definition is None or definition.handler is None:
                return self._response("unavailable", "I can't check your remaining study time right now.")
            try:
                result = await asyncio.wait_for(self.dispatcher.dispatch(
                    "view_study_sessions", StudySessionListArgs(from_date=today, to_date=today).model_dump(mode="json"),
                    execution_context=ToolExecutionContext(student_id=identity.student_id or "", verified=True,
                                                           request_id=uuid4().hex), now=now,
                ), timeout=self.request_timeout_seconds)
            except Exception:
                return self._response("unavailable", "I couldn't check your remaining study time right now. Please try again.")
            if result.output.status != "success":
                return self._response("unavailable", "I couldn't check your remaining study time right now. Please try again.")
            remaining = 0
            for session in result.output.sessions:
                if session.state == "pending" and session.starts_at >= now:
                    remaining += session.planned_duration_minutes
                elif session.state == "in_progress":
                    finish = session.starts_at + timedelta(minutes=session.planned_duration_minutes)
                    if finish > now:
                        remaining += max(1, int((finish - now).total_seconds() / 60 + 0.999))
            hours, minutes = divmod(remaining, 60)
            duration = (f"{hours} hour" + ("s" if hours != 1 else "") if hours else "")
            if minutes:
                duration += (" " if duration else "") + f"{minutes} min"
            duration = duration or "0 min"
            return AgentResponse(status="tool_result", intent="view_study_sessions", tool_name="view_study_sessions",
                message=f"You have about {duration} of scheduled study time left today.", action_ready=True,
                tool_status="success")
        if clean in {"which one is more urgent", "which is more urgent", "which one should i do first"}:
            records_for_intent = {
                AcademicIntent.LIST_TASKS.value: context.tasks,
                AcademicIntent.VIEW_ASSIGNMENTS.value: context.assignments,
                AcademicIntent.VIEW_EXAMS.value: context.exams,
            }.get(prior.intent)
            if records_for_intent is None:
                return None
            available = [row for row in records_for_intent if row.status not in {"completed", "deleted", "ready"}]
            if not available:
                return self._response("clarification", "I don't see any open items in that list to compare.", clarification_needed=True)
            priority_rank = {"high": 0, "medium": 1, "low": 2}
            available.sort(key=lambda row: (row.due_date or date.max, priority_rank.get(row.priority, 1), row.title.casefold()))
            first = available[0]
            key = (first.due_date or date.max, priority_rank.get(first.priority, 1))
            tied = [row for row in available if (row.due_date or date.max, priority_rank.get(row.priority, 1)) == key]
            if len(tied) > 1:
                names = "\n".join(f"• {row.title}" + (f" ({row.subject})" if row.subject else "") for row in tied[:5])
                return self._response("clarification", "These items have the same recorded urgency. Which one do you mean?\n" + names, clarification_needed=True)
            due = f", due {first.due_date.strftime('%d %B %Y')}" if first.due_date else ""
            subject = f" ({first.subject})" if first.subject else ""
            return AgentResponse(status="tool_result", intent=prior.intent,
                message=f"Based on its recorded deadline and priority, {first.title}{subject} looks most urgent{due}.",
                action_ready=True, tool_status="success")
        if clean != "what about tomorrow":
            return None
        from app.schemas.ai_agent import AssignmentListArgs, ExamListArgs, TaskListArgs

        local_tomorrow = now.astimezone(ZoneInfo(context.timezone)).date() + timedelta(days=1)
        choices = {
            AcademicIntent.LIST_TASKS.value: ("list_tasks", TaskListArgs(status="open", due_from=local_tomorrow, due_to=local_tomorrow)),
            AcademicIntent.VIEW_ASSIGNMENTS.value: ("view_assignments", AssignmentListArgs(status="open", due_from=local_tomorrow, due_to=local_tomorrow)),
            AcademicIntent.VIEW_EXAMS.value: ("view_exams", ExamListArgs(period="all", from_date=local_tomorrow, to_date=local_tomorrow)),
        }
        selected = choices.get(prior.intent)
        if selected is None:
            return None
        tool_name, arguments = selected
        try:
            dispatched = await asyncio.wait_for(self.dispatcher.dispatch(
                tool_name, arguments.model_dump(mode="json"),
                execution_context=ToolExecutionContext(
                    student_id=identity.student_id or "", verified=True, request_id=uuid4().hex,
                ), now=now,
            ), timeout=self.request_timeout_seconds)
        except Exception:
            return self._response("unavailable", "I couldn't check tomorrow's academic work right now. Please try again.")
        if dispatched.output.status != "success":
            return self._response("unavailable", "I couldn't check tomorrow's academic work right now. Please try again.")
        items = getattr(dispatched.output, "items", [])
        if not items:
            label = {"view_exams": "exams", "view_assignments": "assignments", "list_tasks": "tasks"}[tool_name]
            message = f"I couldn't find any {label} due tomorrow ({local_tomorrow.strftime('%d %B %Y')})."
        else:
            message = f"For tomorrow ({local_tomorrow.strftime('%d %B %Y')}):\n" + "\n".join(
                f"• {getattr(item, 'title', getattr(item, 'name', 'Academic item'))}"
                + (f" · {item.subject}" if getattr(item, "subject", None) else "")
                + (f" · {str(getattr(item, 'status', getattr(item, 'preparation_status', ''))).replace('_', ' ')}"
                   if getattr(item, "status", None) or getattr(item, "preparation_status", None) else "")
                for item in items[:20]
            )
        return AgentResponse(status="tool_result", intent=prior.intent, tool_name=tool_name,
            message=message[:1200], action_ready=True, tool_status="success",
            result_data=dispatched.output.model_dump(mode="json"))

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
            registered_subjects = list(context.subjects) if context else []
            # Model entities may help resolve a request, but cannot create a subject
            # filter unless the student actually named that authorized subject.
            explicit = [
                subject for subject in registered_subjects
                if self._subject_was_supplied(text, subject)
            ]
            if not explicit and e.subject and self._subject_was_supplied(text, e.subject):
                return {}, "I couldn't match that subject to the verified student context. Please choose a registered subject."
            subjects = explicit or registered_subjects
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
        # Phrase matching must respect token boundaries: e.g. "AI" must not
        # match the letters inside "available" in a study-duration request.
        if re.search(rf"(?<!\w){re.escape(subject)}(?!\w)", text, re.I):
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
        *,
        user_message: str | None = None,
    ) -> None:
        if not identity.verified:
            return
        memory.student_id = identity.student_id
        memory.updated_at = now
        memory.turns.append(AgentTurn(
            intent=result.intent.value if result else "deterministic",
            outcome=response.status,
            message=response.message[:400],
            user_message=user_message[:500] if user_message else None,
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
    def _natural_confirmation(text: str) -> str | None:
        clean = " ".join((text or "").casefold().strip().rstrip(".!? ").split())
        if clean in {"yes, save it", "yes save it", "go ahead", "go ahead and save it", "yes, go ahead", "yes go ahead", "please save it"}:
            return "CONFIRM"
        if clean in {"no, cancel that", "no cancel that", "actually, never mind", "actually never mind", "never mind", "forget it", "don't save it", "do not save it"}:
            return "CANCEL"
        return None

    @staticmethod
    def _response(status: str, message: str, **kwargs) -> AgentResponse:
        return AgentResponse(status=status, message=message, **kwargs)

