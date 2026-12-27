"""Verified WhatsApp adapter for the internal agent and structured self-service controls."""

import re
from datetime import datetime, timezone

from app.ai.tool_registry import ToolDispatchError, ToolExecutionContext
from app.schemas.ai_agent import (
    AssignmentListArgs,
    ExamListArgs,
    ProgressArgs,
    ReminderListArgs,
    TaskListArgs,
)
from app.schemas.adaptive_learning import RecommendationFeedbackInput
from app.schemas.ai_agent import AgentIdentityContext, AgentResponse
from app.services.student_memory_service import StudentMemoryService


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
        command = clean.casefold()
        response = None
        try:
            response = await self._deterministic_read_command(clean, identity)
            if response is None and command in {"memory", "memory view", "show memory", "show my preferences"}:
                response = await self._view_memory(identity)
            match = re.fullmatch(r"memory delete ([A-Za-z0-9-]{1,64})", clean, re.I)
            if response is None and match:
                response = await self._delete_memory(identity, match.group(1))
            match = re.fullmatch(r"memory correct ([A-Za-z0-9-]{1,64})\s+(value|subject|duration_minutes)=(.{1,500})", clean, re.I)
            if response is None and match:
                response = await self._correct_memory(identity, match.group(1), match.group(2).casefold(), match.group(3).strip())
            if response is None and command in {"recommendations", "show recommendations", "show my recommendations"}:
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
        except Exception:
            # Never reflect student content, provider output, or database errors.
            response = AgentResponse(status="unavailable", message="That request could not be completed right now.")
        if response is not None:
            return await self._remember_control_response(identity, source_message_id, response)
        response = await self.agent.handle(
            text, identity=identity, synthetic_input=synthetic_input,
            source_message_id=source_message_id,
            external_data_authorized=external_data_authorized,
        )
        response = self._format_agent_response(AgentResponse.model_validate(response))
        return await self._remember_control_response(identity, source_message_id, response)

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
            details = "; ".join(
                f"{key.replace('_', ' ')}: {value}"
                for key, value in sorted(response.confirmation_arguments.items())
            )
            message = "Review the exact details, then reply CONFIRM before they expire."
            if details:
                message += "\n" + details
            return response.model_copy(update={"message": message[:4096]})
        if response.status != "tool_result" or not response.result_data:
            return response
        data = response.result_data
        items = data.get("items") if isinstance(data, dict) else None
        if isinstance(items, list):
            lines = []
            for item in items[:20]:
                if not isinstance(item, dict):
                    continue
                title = item.get("title") or item.get("name") or "Academic item"
                subject = item.get("subject")
                due = item.get("due_date") or item.get("exam_date")
                status = item.get("status") or item.get("preparation_status")
                parts = [str(title)]
                if subject:
                    parts.append(str(subject))
                if due:
                    parts.append(f"date {due}")
                if status:
                    parts.append(str(status))
                lines.append("• " + " · ".join(parts))
            message = response.message if not lines else response.message + "\n" + "\n".join(lines)
            return response.model_copy(update={"message": message[:4096]})
        progress = data.get("progress") if isinstance(data, dict) else None
        if isinstance(progress, dict):
            completion = progress.get("completion_rate_percent")
            completion_text = "not enough due-date data" if completion is None else f"{completion:.0f}%"
            actual = progress.get("actual_logged_study_minutes")
            actual_text = "not logged" if actual is None else f"{actual} minutes"
            message = (
                f"Progress ({progress.get('period', 'period')}): {progress.get('completed_tasks', 0)} tasks and "
                f"{progress.get('completed_assignments', 0)} assignments completed; completion rate {completion_text}; "
                f"{progress.get('planned_study_minutes', 0)} planned study minutes; {actual_text} actual study time recorded."
            )
            return response.model_copy(update={"message": message[:4096]})
        return response

    async def _deterministic_read_command(self, text, identity):
        command = " ".join(text.casefold().split())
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
                labels = {"list_tasks": "tasks", "view_assignments": "assignments", "view_exams": "exams"}
                return f"No {labels.get(name, 'records')} found."
            lines = []
            for item in items[:20]:
                title = getattr(item, "title", None) or getattr(item, "name", "Academic item")
                subject = getattr(item, "subject", None)
                due = getattr(item, "due_date", None) or getattr(item, "exam_date", None)
                status = getattr(item, "status", None) or getattr(item, "preparation_status", None)
                parts = [str(title)]
                if subject:
                    parts.append(str(subject))
                if due:
                    parts.append(f"date {due}")
                if status:
                    parts.append(str(status))
                lines.append("• " + " · ".join(parts))
            return (output.message + "\n" + "\n".join(lines))[:480]
        progress = getattr(output, "progress", None)
        if progress is not None:
            completion = "not enough due-date data" if progress.completion_rate_percent is None else f"{progress.completion_rate_percent:.0f}%"
            actual = "not logged" if progress.actual_logged_study_minutes is None else f"{progress.actual_logged_study_minutes} minutes"
            return (f"Progress ({progress.period}): {progress.completed_tasks} tasks and "
                    f"{progress.completed_assignments} assignments completed; completion rate {completion}; "
                    f"{progress.planned_study_minutes} planned study minutes; {actual} actual study time recorded.")
        reminder_items = getattr(output, "items", None)
        if reminder_items is not None:
            return output.message
        return output.message[:480]

    async def _view_memory(self, identity):
        if self.memory is None:
            return AgentResponse(status="unavailable", message="Saved learning preferences are unavailable right now.")
        entries = await self.memory.retrieve(identity.student_id, limit=8)
        if not entries:
            return AgentResponse(status="tool_result", message="There are no saved learning preferences yet.", tool_status="success")
        lines = [f"• {item.kind.replace('_', ' ')}: {item.value} (ID {item.memory_id})" for item in entries]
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
        value = int(raw_value) if field == "duration_minutes" and raw_value.isdecimal() else raw_value
        if field == "duration_minutes" and not isinstance(value, int):
            return AgentResponse(status="clarification", message="Duration must be a whole number of minutes.", clarification_needed=True)
        await self.memory.correct(identity.student_id, memory_id, expected_version=entry.state_version, changes={field: value})
        return AgentResponse(status="tool_result", message="Saved preference corrected.", tool_status="success")

    async def _show_recommendations(self, identity):
        recommendations = getattr(self.agent, "recommendation_service", None)
        if recommendations is None:
            return AgentResponse(status="unavailable", message="Personalized recommendations are unavailable right now.")
        items = await recommendations.generate(identity.student_id, limit=5)
        if not items:
            return AgentResponse(status="tool_result", message="There are no current recommendations.", tool_status="success")
        lines = [f"• {item.suggested_action} (ID {item.recommendation_id})" for item in items]
        return AgentResponse(status="tool_result", message=("Suggestions based on recorded academic information:\n" + "\n".join(lines))[:480], tool_status="success")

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
