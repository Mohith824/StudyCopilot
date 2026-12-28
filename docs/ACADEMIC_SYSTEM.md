# Academic tools, planning, adaptation, and progress

## Academic tool groups

The provider-independent registry defines contracts for task create/list/update/complete/delete, assignment create/list, exam create/list, study-plan generate/reschedule, reminder set/view, progress view, and preference update. Phase 5/6 services implement academic records, planning, reminders and summaries. Tool schemas validate inputs and outputs before dispatch. Missing real implementations remain unavailable; tests use explicitly labelled mock tools. The model does not calculate a schedule, authorize a student, or choose database IDs as trusted references.

## Deterministic study planning

The study planner takes authorized subjects, active task/assignment/exam context, due dates, remaining workload, explicit priorities, student timezone and available minutes. It excludes completed/deleted sources, leaves date-only deadlines as dates, does not invent durations or subjects, schedules no past sessions, accounts for configured breaks and splits known workload into bounded sessions. Work without a duration estimate or outside capacity is reported as unscheduled. Preview is separate from confirmed persistence.

Default priority score is a weighted sum:

```text
score = 0.25 × deadline_proximity
      + 0.20 × academic_importance
      + 0.15 × overdue
      + 0.20 × exam_urgency
      + 0.10 × remaining_workload
      + 0.10 × explicit_priority
```

Each normalized component is bounded by the planner's policy. Deadline proximity/overdue reflect recorded deadlines, exam urgency uses recorded exam timing, remaining workload uses explicit remaining estimates, and explicit priority uses user input. The component values are not measures of ability. Deterministic tie-break order is descending score, earliest due date (unknown last), record type, case-insensitive title, then source ID. Default block/break values and configurable weights are in `app/services/study_planning_service.py`.

## Adaptive scheduling

Only completed sessions with an explicitly recorded actual duration and a positive planned duration are observations. For session age `d` days and configured half-life `h`:

```text
weight = exp(-ln(2) × d / h)
ratio = actual_completed_minutes / planned_duration_minutes
weighted_ratio = Σ(ratio × weight) / Σ(weight)
adjustment = clamp(weighted_ratio, 1 - max_adjustment, 1 + max_adjustment)
```

The default observation window is 90 days, half-life 30 days and maximum adjustment 20%. Adaptation needs a configured minimum sample count; otherwise the baseline plan is used. Session block duration is clamped to 20–90 minutes. Subject estimates are adjusted only where a subject has enough recorded observations and an existing estimate. The algorithm does not infer mastery, ability or motivation. Explicit difficult-subject/preferences memory can affect priorities only when sourced as explicit student input.

## Progress metrics and denominators

- Task/assignment counts classify source records by stored status and period; deleted records are excluded. Overdue counts compare the recorded deadline with the student's local reporting boundary and active status.
- Completion rate = completed eligible records / completed + eligible pending eligible records × 100. If historical collection coverage is incomplete, the response flags that fact; it does not present a complete rate as known.
- Planned study minutes sum planned sessions in the selected period after deduplicating stable session IDs across plan versions. Actual study minutes sum only explicitly logged actual durations for completed sessions. Missing actual duration is `null`/unknown, not zero.
- Completed/skipped session counts use stored session state; completion is never inferred from a scheduled time.
- Subject-wise study minutes aggregate sessions carrying that subject label. Unknown subjects are not synthesized.
- Study consistency uses distinct local calendar dates with explicitly completed study activity divided by calendar days in the period. Current streak counts backward from today if today is active, otherwise from yesterday; longest streak is the longest contiguous run in available history. No history is reported as insufficient, not a zero learning outcome.
- Estimated-versus-actual duration compares task estimates only where an explicitly linked completed session has a recorded actual duration. It is not a grade or proficiency estimate.

Daily, weekly and monthly boundaries are calculated in the student's IANA timezone, then converted to UTC for storage queries. Repeated plan history and repeated operation IDs are deduplicated before aggregation. Low engagement is not evidence of poor academic performance or mastery.

Relevant implementations: `app/services/study_planning_service.py`, `app/services/adaptive_scheduling_service.py`, `app/services/student_progress_service.py`, `app/services/academic_recommendation_service.py`.
