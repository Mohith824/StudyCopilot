"""Trusted adapters from validated agent contracts to academic services."""

from app.ai.tool_registry import ToolDefinition, ToolPreviewResult, ToolRegistry, create_unavailable_tool_registry
from app.schemas.ai_agent import (
    AcademicRecord,
    AssignmentToolOutput,
    ExamRecord,
    ExamToolOutput,
    RecordReferenceArgs,
    ReminderRecord,
    TaskToolOutput,
)
from app.schemas.academic import AcademicRecordCreate, AcademicRecordUpdate, ExamCreate, ExamUpdate


def create_academic_tool_registry(academics, exams, study_planner=None, reminder_service=None, progress_service=None,
                                  adaptive_planner=None) -> ToolRegistry:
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
    if reminder_service is not None:
        from app.schemas.ai_agent import ReminderListArgs, ReminderSetArgs, ReminderToolOutput

        async def set_reminder(args: ReminderSetArgs, context):
            reminder = await reminder_service.set_custom(
                context.student_id, args.reference, args.reminder_at, context.request_id
            )
            return ReminderToolOutput(status="success", message="Reminder scheduled; it has not been sent.",
                item=ReminderRecord(reference=reminder.reminder_id, title=reminder.title,
                                    remind_at=reminder.remind_at, status="upcoming"))

        async def view_reminders(args: ReminderListArgs, context):
            return await reminder_service.view(context.student_id, args.status)

        registry.replace(ToolDefinition("set_reminder", ReminderSetArgs, ReminderToolOutput,
                                        handler=set_reminder, mutating=True))
        registry.replace(ToolDefinition("view_reminders", ReminderListArgs, ReminderToolOutput,
                                        handler=view_reminders, mutating=False))
    if progress_service is not None:
        from app.schemas.ai_agent import ProgressArgs, ProgressSummary, ProgressToolOutput

        async def view_progress(args: ProgressArgs, context):
            report = await progress_service.report(context.student_id, args.period)
            data = report.model_dump()
            summary = ProgressSummary(
                period=data["period"], period_start=data["period_start"], period_end=data["period_end"],
                timezone=data["timezone"], completed_tasks=data["completed_tasks"],
                completed_assignments=data["completed_assignments"], pending_tasks=data["pending_tasks"],
                pending_assignments=data["pending_assignments"], overdue_tasks=data["overdue_tasks"],
                overdue_assignments=data["overdue_assignments"],
                completion_rate_numerator=data["completion_rate_numerator"],
                completion_rate_denominator=data["completion_rate_denominator"],
                completion_rate_percent=data["completion_rate_percent"],
                planned_study_minutes=data["planned_study_minutes"],
                actual_logged_study_minutes=data["actual_logged_study_minutes"],
                completed_sessions=data["completed_sessions"], skipped_sessions=data["skipped_sessions"],
                consistency_active_days=data["consistency_active_days"],
                consistency_days_in_period=data["consistency_days_in_period"],
                current_streak_days=data["current_streak_days"], longest_streak_days=data["longest_streak_days"],
                consistency_percent=data["consistency_percent"], subject_durations=data["subject_durations"],
                duration_comparisons=data["duration_comparisons"],
                data_limitations=data["data_limitations"], recommendations=data["recommendations"],
            )
            return ProgressToolOutput(status="success", message="Recorded academic activity summary.", progress=summary)

        registry.replace(ToolDefinition("view_progress", ProgressArgs, ProgressToolOutput,
                                        handler=view_progress, mutating=False, timeout_seconds=10))
    if study_planner is not None or adaptive_planner is not None:
        planner_service = adaptive_planner or study_planner
        base_planner = planner_service.planner if adaptive_planner is not None else planner_service
        from app.schemas.ai_agent import (
            StudyPlanGenerateArgs, StudyPlanRescheduleArgs, StudyPlanToolOutput,
            StudySessionListArgs, StudySessionListOutput, StudySessionUpdateArgs,
            StudySessionUpdateOutput,
        )
        from app.schemas.study_plan import StudyPlanPreview

        async def _preview(args, context, *, period):
            student = await planner_service.planner._context(context.student_id) if adaptive_planner is not None else await planner_service._context(context.student_id)
            available = args.available_minutes
            # An empty list means the request did not select a subject. Keep the
            # full authorized profile scope in that case; passing [] through to
            # StudyPlanningService would be rejected as an invalid filter even
            # though no filter is the normal conversational planning default.
            subjects = (args.subjects or student.subjects) if hasattr(args, "subjects") else student.subjects
            preferences = args.preferences if hasattr(args, "preferences") else student.study_preferences.model_dump(exclude_none=True)
            preview = await planner_service.preview(
                context.student_id, period=period, start_date=args.study_date,
                available_minutes=available, subjects=subjects, preferences=preferences,
                priority_overrides=args.priority_overrides,
            )
            payload = {"preview": preview.model_dump(mode="json")}
            return ToolPreviewResult(_plan_output(preview.plan, preview=True), payload)

        async def preview_generate(args, context):
            return await _preview(args, context, period=args.period)

        async def save_plan(args, context):
            if not context.confirmation_payload or "preview" not in context.confirmation_payload:
                return StudyPlanToolOutput(status="denied", message="A reviewed plan preview is required.")
            preview = StudyPlanPreview.model_validate(context.confirmation_payload["preview"])
            saved = await planner_service.save_preview(context.student_id, preview, context.request_id)
            return _plan_output(saved, preview=False)

        async def preview_reschedule(args, context):
            return await _preview(args, context, period=args.period)

        async def list_study_sessions(args: StudySessionListArgs, context):
            timezone_name, sessions = await base_planner.list_sessions(
                context.student_id, from_date=args.from_date, to_date=args.to_date,
            )
            return StudySessionListOutput(
                status="success",
                message="Scheduled study sessions retrieved." if sessions else "No scheduled study sessions were found for that date range.",
                timezone=timezone_name, sessions=sessions,
            )

        async def update_study_session(args: StudySessionUpdateArgs, context):
            await base_planner.update_session(
                context.student_id, period=args.period, start_date=args.start_date,
                plan_version=args.plan_version, state_version=args.state_version,
                session_id=args.session_id, new_state=args.new_state,
                operation_id=context.request_id,
                actual_completed_minutes=args.actual_completed_minutes,
            )
            timezone_name, sessions = await base_planner.list_sessions(context.student_id)
            updated = next((session for session in sessions if session.session_id == args.session_id), None)
            if updated is None:
                return StudySessionUpdateOutput(status="failed", message="The session update was not found after saving.")
            action = "completed" if args.new_state == "completed" else "skipped"
            return StudySessionUpdateOutput(
                status="success", message=f"Study session marked {action}.",
                timezone=timezone_name, session=updated,
            )

        registry.replace(ToolDefinition(
            "view_study_sessions", StudySessionListArgs, StudySessionListOutput,
            handler=list_study_sessions, mutating=False, timeout_seconds=10,
        ))
        registry.replace(ToolDefinition(
            "update_study_session", StudySessionUpdateArgs, StudySessionUpdateOutput,
            handler=update_study_session, mutating=True, timeout_seconds=10,
        ))

        registry.replace(ToolDefinition(
            "generate_study_plan", StudyPlanGenerateArgs, StudyPlanToolOutput,
            handler=save_plan, mutating=True, preview_handler=preview_generate, timeout_seconds=10,
        ))
        registry.replace(ToolDefinition(
            "reschedule_study_plan", StudyPlanRescheduleArgs, StudyPlanToolOutput,
            handler=save_plan, mutating=True, preview_handler=preview_reschedule, timeout_seconds=10,
        ))
    return registry


def _plan_output(plan, *, preview: bool):
    from app.schemas.ai_agent import StudySession, StudyPlanToolOutput
    if plan.sessions:
        message = ("Plan preview is ready. Session lengths are estimates; review the schedule and reply CONFIRM to save this exact version."
                   if preview else "Study plan saved. The confirmed schedule is below; session lengths are estimates.")
    elif plan.unscheduled_work:
        message = ("No sessions could be scheduled. The work below needs a duration estimate or does not fit in the available window."
                   if preview else "Study plan saved with no sessions. The work below needs a duration estimate or does not fit in the available window.")
    else:
        message = ("No eligible open academic work was found for this date and subject scope. No sessions are proposed."
                   if preview else "Study plan saved with no sessions because no eligible open academic work matched this date and subject scope.")
    return StudyPlanToolOutput(
        status="success",
        message=message,
        sessions=[StudySession(subject=session.subject, activity=session.source_title,
                               starts_at=session.starts_at,
                               duration_minutes=session.planned_duration_minutes,
                               duration_is_estimated=session.duration_is_estimated)
                  for session in plan.sessions],
        plan_id=plan.plan_id, plan_version=plan.plan_version, period=plan.period,
        timezone=plan.timezone,
        unscheduled=[item.model_dump(mode="json") for item in plan.unscheduled_work], preview=preview,
        adaptive_mode=plan.adaptive_mode, adaptive_adjustments=plan.adaptive_adjustments,
        recommendations=plan.recommendations,
    )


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
        timezone=record.timezone,
        syllabus_topics=record.syllabus_topics,
        estimated_preparation_minutes=record.estimated_preparation_minutes,
        preparation_status=record.preparation_status,
        days_remaining=record.days_remaining,
    )
