"""Trusted adapters from validated agent contracts to academic services."""

from app.ai.tool_registry import ToolDefinition, ToolRegistry, create_unavailable_tool_registry
from app.schemas.ai_agent import (
    AcademicRecord,
    AssignmentToolOutput,
    ExamRecord,
    ExamToolOutput,
    RecordReferenceArgs,
    TaskToolOutput,
)
from app.schemas.academic import AcademicRecordCreate, AcademicRecordUpdate, ExamCreate, ExamUpdate


def create_academic_tool_registry(academics, exams) -> ToolRegistry:
    """Build the normal allowlist and replace only implemented Phase 5 tools."""
    from app.schemas.ai_agent import (
        AssignmentCreateArgs,
        AssignmentListArgs,
        AssignmentUpdateArgs,
        ExamCreateArgs,
        ExamListArgs,
        ExamUpdateArgs,
        TaskCreateArgs,
        TaskListArgs,
        TaskUpdateArgs,
    )

    registry = create_unavailable_tool_registry()

    async def create_task(args: TaskCreateArgs, context):
        record = await academics.create(
            context.student_id, "task", AcademicRecordCreate.model_validate(args.model_dump()), context.request_id
        )
        return TaskToolOutput(status="success", message="Task saved.", item=_task_item(record))

    async def list_tasks(args: TaskListArgs, context):
        records = await academics.list(
            context.student_id, "task", status=args.status, subject=args.subject,
            due_from=args.due_from, due_to=args.due_to, time_filter=args.time_filter,
        )
        return TaskToolOutput(status="success", message=f"Found {len(records)} task(s).", items=[_task_item(r) for r in records])

    async def update_task(args: TaskUpdateArgs, context):
        values = args.model_dump(exclude_unset=True)
        reference = values.pop("reference")
        values = {key: value for key, value in values.items() if value is not None}
        record = await academics.update(
            context.student_id, "task", reference, AcademicRecordUpdate.model_validate(values), context.request_id
        )
        return TaskToolOutput(status="success", message="Task updated.", item=_task_item(record))

    async def complete_task(args: RecordReferenceArgs, context):
        record = await academics.complete(context.student_id, args.reference, context.request_id)
        return TaskToolOutput(status="success", message="Task marked completed.", item=_task_item(record))

    async def delete_task(args: RecordReferenceArgs, context):
        deleted = await academics.delete(context.student_id, "task", args.reference, context.request_id)
        if not deleted:
            return TaskToolOutput(status="failed", message="Task was not found.")
        return TaskToolOutput(status="success", message="Task deleted.")

    async def add_assignment(args: AssignmentCreateArgs, context):
        record = await academics.create(
            context.student_id, "assignment", AcademicRecordCreate.model_validate(args.model_dump()), context.request_id
        )
        return AssignmentToolOutput(status="success", message="Assignment saved.", item=_task_item(record))

    async def view_assignments(args: AssignmentListArgs, context):
        records = await academics.list(
            context.student_id, "assignment", status=args.status, subject=args.subject,
            due_from=args.due_from, due_to=args.due_to, time_filter=args.time_filter,
        )
        return AssignmentToolOutput(status="success", message=f"Found {len(records)} assignment(s).", items=[_task_item(r) for r in records])

    async def update_assignment(args: AssignmentUpdateArgs, context):
        values = args.model_dump(exclude_unset=True)
        reference = values.pop("reference")
        values = {key: value for key, value in values.items() if value is not None}
        record = await academics.update(
            context.student_id, "assignment", reference, AcademicRecordUpdate.model_validate(values), context.request_id
        )
        return AssignmentToolOutput(status="success", message="Assignment updated.", item=_task_item(record))

    async def add_exam(args: ExamCreateArgs, context):
        values = args.model_dump()
        values["title"] = values.pop("name")
        record = await exams.add(
            context.student_id, ExamCreate.model_validate(values), context.request_id
        )
        return ExamToolOutput(status="success", message="Exam saved.", item=_exam_item(record))

    async def view_exams(args: ExamListArgs, context):
        records = await exams.list(
            context.student_id, period=args.period, subject=args.subject,
            from_date=args.from_date, to_date=args.to_date,
        )
        return ExamToolOutput(status="success", message=f"Found {len(records)} exam(s).", items=[_exam_item(r) for r in records])

    async def update_exam(args: ExamUpdateArgs, context):
        values = args.model_dump(exclude_unset=True)
        reference = values.pop("reference")
        values = {key: value for key, value in values.items() if value is not None}
        if "name" in values:
            values["title"] = values.pop("name")
        record = await exams.update(
            context.student_id, reference, ExamUpdate.model_validate(values), context.request_id
        )
        return ExamToolOutput(status="success", message="Exam updated.", item=_exam_item(record))

    async def delete_exam(args: RecordReferenceArgs, context):
        deleted = await exams.delete(context.student_id, args.reference, context.request_id)
        if not deleted:
            return ExamToolOutput(status="failed", message="Exam was not found.")
        return ExamToolOutput(status="success", message="Exam deleted.")

    handlers = {
        "create_task": (TaskCreateArgs, TaskToolOutput, create_task, True),
        "list_tasks": (TaskListArgs, TaskToolOutput, list_tasks, False),
        "update_task": (TaskUpdateArgs, TaskToolOutput, update_task, True),
        "complete_task": (RecordReferenceArgs, TaskToolOutput, complete_task, True),
        "delete_task": (RecordReferenceArgs, TaskToolOutput, delete_task, True),
        "add_assignment": (AssignmentCreateArgs, AssignmentToolOutput, add_assignment, True),
        "view_assignments": (AssignmentListArgs, AssignmentToolOutput, view_assignments, False),
        "update_assignment": (AssignmentUpdateArgs, AssignmentToolOutput, update_assignment, True),
        "add_exam": (ExamCreateArgs, ExamToolOutput, add_exam, True),
        "view_exams": (ExamListArgs, ExamToolOutput, view_exams, False),
        "update_exam": (ExamUpdateArgs, ExamToolOutput, update_exam, True),
        "delete_exam": (RecordReferenceArgs, ExamToolOutput, delete_exam, True),
    }
    for name, (input_model, output_model, handler, mutating) in handlers.items():
        registry.replace(ToolDefinition(
            name, input_model, output_model, handler=handler, mutating=mutating,
        ))
    return registry


def _task_item(record) -> AcademicRecord:
    return AcademicRecord(
        reference=record.title,
        title=record.title,
        description=record.description,
        subject=record.subject,
        due_date=record.due_date,
        due_time=record.due_time,
        estimated_study_minutes=record.estimated_study_minutes,
        priority=record.priority,
        status=record.status,
        created_at=record.created_at,
        updated_at=record.updated_at,
        completed_at=record.completed_at,
    )


def _exam_item(record) -> ExamRecord:
    return ExamRecord(
        reference=record.title,
        name=record.title,
        subject=record.subject,
        exam_date=record.exam_date,
        exam_time=record.exam_time,
        syllabus_topics=record.syllabus_topics,
        estimated_preparation_minutes=record.estimated_preparation_minutes,
        preparation_status=record.preparation_status,
        days_remaining=record.days_remaining,
    )
