"""Provider-neutral academic tool contracts and controlled dispatch."""

import asyncio
import hashlib
import hmac
import json
import logging
from dataclasses import dataclass
from datetime import datetime, timedelta, timezone
from typing import Awaitable, Callable, TypeVar

from pydantic import BaseModel, ValidationError

from app.schemas.ai_agent import (
    AssignmentCreateArgs,
    AssignmentListArgs,
    AssignmentUpdateArgs,
    AssignmentToolOutput,
    ExamCreateArgs,
    ExamListArgs,
    ExamUpdateArgs,
    ExamToolOutput,
    PreferencesToolOutput,
    PreferencesUpdateArgs,
    ProgressArgs,
    ProgressToolOutput,
    RecordReferenceArgs,
    ReminderListArgs,
    ReminderSetArgs,
    ReminderToolOutput,
    StudyPlanGenerateArgs,
    StudyPlanRescheduleArgs,
    StudyPlanToolOutput,
    StudySessionListArgs,
    StudySessionListOutput,
    StudySessionUpdateArgs,
    StudySessionUpdateOutput,
    TaskCreateArgs,
    TaskListArgs,
    TaskToolOutput,
    TaskUpdateArgs,
    ToolOutput,
)
from app.schemas.ai_intent import AcademicIntent

logger = logging.getLogger(__name__)

TInput = TypeVar("TInput", bound=BaseModel)
TOutput = TypeVar("TOutput", bound=ToolOutput)
ToolHandler = Callable[[BaseModel, "ToolExecutionContext"], Awaitable[BaseModel]]


class ToolDispatchError(Exception):
    """Sanitized tool routing/validation error."""

    def __init__(self, code: str):
        self.code = code
        super().__init__(code)


@dataclass(frozen=True)
class ToolExecutionContext:
    student_id: str
    verified: bool
    request_id: str
    confirmation_payload: dict[str, object] | None = None


@dataclass(frozen=True)
class ToolConfirmationGrant:
    student_id: str
    tool_name: str
    arguments_digest: str
    expires_at: datetime


@dataclass(frozen=True)
class ToolDispatchResult:
    tool_name: str
    output: ToolOutput
    mock_tool: bool = False
    trusted_payload: dict[str, object] | None = None


@dataclass(frozen=True)
class ToolPreviewResult:
    output: ToolOutput
    trusted_payload: dict[str, object]


@dataclass(frozen=True)
class ToolDefinition:
    name: str
    input_model: type[BaseModel]
    output_model: type[ToolOutput]
    handler: ToolHandler | None = None
    mutating: bool = False
    mock_tool: bool = False
    timeout_seconds: float = 5.0
    preview_handler: Callable[[BaseModel, ToolExecutionContext], Awaitable[ToolPreviewResult]] | None = None


class ToolRegistry:
    def __init__(self):
        self._tools: dict[str, ToolDefinition] = {}

    def register(self, definition: ToolDefinition) -> None:
        if not definition.name or definition.name in self._tools:
            raise ValueError("tool name must be unique and non-empty")
        if not issubclass(definition.input_model, BaseModel) or not issubclass(definition.output_model, ToolOutput):
            raise TypeError("tools require Pydantic input and ToolOutput schemas")
        if definition.mock_tool and definition.handler is None:
            raise ValueError("a mock tool requires an explicitly supplied handler")
        if definition.timeout_seconds <= 0:
            raise ValueError("tool timeout must be positive")
        self._tools[definition.name] = definition

    def replace(self, definition: ToolDefinition) -> None:
        """Replace a known unavailable contract with an implemented handler."""
        if definition.name not in self._tools:
            raise ValueError("only a registered tool contract can be replaced")
        if not issubclass(definition.input_model, BaseModel) or not issubclass(definition.output_model, ToolOutput):
            raise TypeError("tools require Pydantic input and ToolOutput schemas")
        if definition.mock_tool and definition.handler is None:
            raise ValueError("a mock tool requires an explicitly supplied handler")
        if definition.timeout_seconds <= 0:
            raise ValueError("tool timeout must be positive")
        self._tools[definition.name] = definition

    def get(self, name: str) -> ToolDefinition | None:
        return self._tools.get(name)

    def names(self) -> tuple[str, ...]:
        return tuple(sorted(self._tools))

    def definitions(self) -> tuple[ToolDefinition, ...]:
        return tuple(self._tools[name] for name in sorted(self._tools))


class ToolDispatcher:
    """Validates calls, enforces identity/confirmation and contains handler failures."""

    def __init__(self, registry: ToolRegistry):
        self.registry = registry

    async def dispatch(
        self,
        tool_name: str,
        arguments: dict[str, object],
        *,
        execution_context: ToolExecutionContext,
        confirmation: ToolConfirmationGrant | None = None,
        now: datetime | None = None,
    ) -> ToolDispatchResult:
        current_time = now or datetime.now(timezone.utc)
        if current_time.tzinfo is None or current_time.utcoffset() is None:
            raise ToolDispatchError("invalid_clock")
        current_time = current_time.astimezone(timezone.utc)
        definition = self.registry.get(tool_name)
        if definition is None:
            raise ToolDispatchError("unknown_tool")
        if not execution_context.verified or not execution_context.student_id:
            return self._status(definition, "denied", "verified_identity_required")
        if not isinstance(arguments, dict):
            raise ToolDispatchError("invalid_arguments")
        try:
            wire = json.dumps(arguments, ensure_ascii=False, separators=(",", ":"))
            validated = definition.input_model.model_validate_json(wire)
        except (TypeError, ValueError, ValidationError):
            raise ToolDispatchError("invalid_arguments") from None

        if definition.handler is None:
            return self._status(definition, "unavailable", "feature_unavailable")
        if definition.mutating and not self._confirmation_valid(
            definition, validated, execution_context, confirmation, current_time
        ):
            return self._status(definition, "denied", "confirmation_required")
        try:
            raw_output = await asyncio.wait_for(
                definition.handler(
                    validated,
                    ToolExecutionContext(
                        student_id=execution_context.student_id,
                        verified=True,
                        request_id=execution_context.request_id,
                        confirmation_payload=execution_context.confirmation_payload,
                    ),
                ),
                timeout=definition.timeout_seconds,
            )
            output = definition.output_model.model_validate(raw_output)
            return ToolDispatchResult(tool_name, output, definition.mock_tool)
        except asyncio.TimeoutError:
            logger.error("academic_tool_failed stage=execution tool=%s error_type=TimeoutError", tool_name)
            return self._status(definition, "failed", "That took too long. Please try again.")
        except Exception as exc:
            validation_code = _known_plan_validation_code(exc) if tool_name in {
                "generate_study_plan", "reschedule_study_plan"
            } else None
            suffix = f" validation_code={validation_code}" if validation_code else ""
            logger.error("academic_tool_failed stage=execution tool=%s error_type=%s%s",
                         tool_name, type(exc).__name__, suffix)
            return self._status(definition, "failed", _friendly_tool_failure(exc))

    @staticmethod
    def issue_confirmation(
        definition: ToolDefinition,
        arguments: BaseModel,
        *,
        student_id: str,
        expires_at: datetime,
    ) -> ToolConfirmationGrant:
        if not definition.mutating or not student_id:
            raise ValueError("confirmation grants apply only to an identified mutation")
        if expires_at.tzinfo is None or expires_at.utcoffset() is None:
            raise ValueError("confirmation expiration must be timezone-aware")
        return ToolConfirmationGrant(
            student_id=student_id,
            tool_name=definition.name,
            arguments_digest=ToolDispatcher.arguments_digest(arguments),
            expires_at=expires_at.astimezone(timezone.utc),
        )

    async def preview(self, tool_name: str, arguments: dict[str, object], *,
                      execution_context: ToolExecutionContext) -> ToolDispatchResult:
        definition = self.registry.get(tool_name)
        if definition is None:
            raise ToolDispatchError("unknown_tool")
        if not execution_context.verified or not execution_context.student_id:
            return self._status(definition, "denied", "verified_identity_required")
        if definition.preview_handler is None:
            return self._status(definition, "unavailable", "preview_unavailable")
        try:
            validated = definition.input_model.model_validate_json(
                json.dumps(arguments, ensure_ascii=False, separators=(",", ":"))
            )
            result = await asyncio.wait_for(definition.preview_handler(validated, execution_context),
                                            timeout=definition.timeout_seconds)
            if not isinstance(result, ToolPreviewResult):
                raise ValueError("preview contract invalid")
            output = definition.output_model.model_validate(result.output)
            return ToolDispatchResult(tool_name, output, definition.mock_tool, result.trusted_payload)
        except asyncio.TimeoutError:
            logger.error("academic_tool_failed stage=preview tool=%s error_type=TimeoutError", tool_name)
            return self._status(definition, "failed", "That took too long. Please try again.")
        except Exception as exc:
            validation_code = _known_plan_validation_code(exc) if tool_name in {
                "generate_study_plan", "reschedule_study_plan"
            } else None
            suffix = f" validation_code={validation_code}" if validation_code else ""
            logger.error("academic_tool_failed stage=preview tool=%s error_type=%s%s",
                         tool_name, type(exc).__name__, suffix)
            return self._status(definition, "failed", _friendly_tool_failure(exc))

    @staticmethod
    def arguments_digest(arguments: BaseModel) -> str:
        normalized = arguments.model_dump(mode="json", exclude_none=False)
        payload = json.dumps(normalized, sort_keys=True, separators=(",", ":"), ensure_ascii=False)
        return hashlib.sha256(payload.encode("utf-8")).hexdigest()

    @classmethod
    def _confirmation_valid(
        cls,
        definition: ToolDefinition,
        arguments: BaseModel,
        execution_context: ToolExecutionContext,
        grant: ToolConfirmationGrant | None,
        now: datetime,
    ) -> bool:
        return bool(
            grant is not None
            and grant.student_id == execution_context.student_id
            and grant.tool_name == definition.name
            and grant.expires_at.tzinfo is not None
            and grant.expires_at.utcoffset() is not None
            and grant.expires_at > now
            and hmac.compare_digest(grant.arguments_digest, cls.arguments_digest(arguments))
        )

    @staticmethod
    def _status(definition: ToolDefinition, status: str, message: str) -> ToolDispatchResult:
        return ToolDispatchResult(
            definition.name,
            definition.output_model(status=status, message=message),
            definition.mock_tool,
        )


INTENT_TOOL_MAP: dict[AcademicIntent, str] = {
    AcademicIntent.CREATE_TASK: "create_task",
    AcademicIntent.LIST_TASKS: "list_tasks",
    AcademicIntent.UPDATE_TASK: "update_task",
    AcademicIntent.COMPLETE_TASK: "complete_task",
    AcademicIntent.DELETE_TASK: "delete_task",
    AcademicIntent.ADD_ASSIGNMENT: "add_assignment",
    AcademicIntent.VIEW_ASSIGNMENTS: "view_assignments",
    AcademicIntent.UPDATE_ASSIGNMENT: "update_assignment",
    AcademicIntent.ADD_EXAM: "add_exam",
    AcademicIntent.VIEW_EXAMS: "view_exams",
    AcademicIntent.UPDATE_EXAM: "update_exam",
    AcademicIntent.DELETE_EXAM: "delete_exam",
    AcademicIntent.GENERATE_STUDY_PLAN: "generate_study_plan",
    AcademicIntent.RESCHEDULE_STUDY_PLAN: "reschedule_study_plan",
    AcademicIntent.SET_REMINDER: "set_reminder",
    AcademicIntent.VIEW_REMINDERS: "view_reminders",
    AcademicIntent.VIEW_PROGRESS: "view_progress",
    AcademicIntent.UPDATE_STUDY_PREFERENCES: "update_study_preferences",
}


def create_unavailable_tool_registry() -> ToolRegistry:
    """Register Phase 5-7 contracts without implementing academic business logic."""
    rows: list[tuple[str, type[BaseModel], type[ToolOutput], bool]] = [
        ("create_task", TaskCreateArgs, TaskToolOutput, True),
        ("list_tasks", TaskListArgs, TaskToolOutput, False),
        ("update_task", TaskUpdateArgs, TaskToolOutput, True),
        ("complete_task", RecordReferenceArgs, TaskToolOutput, True),
        ("delete_task", RecordReferenceArgs, TaskToolOutput, True),
        ("add_assignment", AssignmentCreateArgs, AssignmentToolOutput, True),
        ("view_assignments", AssignmentListArgs, AssignmentToolOutput, False),
        ("update_assignment", AssignmentUpdateArgs, AssignmentToolOutput, True),
        ("add_exam", ExamCreateArgs, ExamToolOutput, True),
        ("view_exams", ExamListArgs, ExamToolOutput, False),
        ("update_exam", ExamUpdateArgs, ExamToolOutput, True),
        ("delete_exam", RecordReferenceArgs, ExamToolOutput, True),
        ("generate_study_plan", StudyPlanGenerateArgs, StudyPlanToolOutput, True),
        ("reschedule_study_plan", StudyPlanRescheduleArgs, StudyPlanToolOutput, True),
        ("set_reminder", ReminderSetArgs, ReminderToolOutput, True),
        ("view_reminders", ReminderListArgs, ReminderToolOutput, False),
        ("view_progress", ProgressArgs, ProgressToolOutput, False),
        ("update_study_preferences", PreferencesUpdateArgs, PreferencesToolOutput, True),
        ("view_study_sessions", StudySessionListArgs, StudySessionListOutput, False),
        ("update_study_session", StudySessionUpdateArgs, StudySessionUpdateOutput, True),
    ]
    registry = ToolRegistry()
    for name, input_model, output_model, mutating in rows:
        registry.register(ToolDefinition(name, input_model, output_model, mutating=mutating))
    return registry


def confirmation_expiration(now: datetime, seconds: int = 300) -> datetime:
    if now.tzinfo is None or now.utcoffset() is None:
        raise ValueError("confirmation time must be timezone-aware")
    return now.astimezone(timezone.utc) + timedelta(seconds=seconds)


def _friendly_tool_failure(exc: Exception) -> str:
    """Map known safe domain codes without returning exception details."""
    code = getattr(exc, "code", None)
    if code == "session_not_started":
        return "That study session hasn't started yet. You can mark it complete once it begins."
    if code in {"stale_plan_or_state_version", "concurrent_session_state_change", "session_state_conflict"}:
        return "That study session changed while we were working. Refresh your sessions and try again."
    return "I couldn't complete that request right now. Please try again."


def _known_plan_validation_code(exc: Exception) -> str | None:
    """Return an allowlisted diagnostic code for known planner validation errors."""
    if not isinstance(exc, ValueError):
        return None
    codes = {
        "invalid planning window": "invalid_planning_window",
        "subjects must come from authorized student context": "invalid_subject_scope",
        "adaptive session block must be between 20 and 90 minutes": "invalid_session_block",
        "planner clock must be timezone-aware": "invalid_planner_clock",
        "priority override must identify one authorized academic record": "invalid_priority_reference",
        "adaptive workload estimate is invalid": "invalid_workload_adjustment",
        "study end must be after study start within the same day": "invalid_study_hours",
    }
    return codes.get(str(exc), "planner_validation_failed")

