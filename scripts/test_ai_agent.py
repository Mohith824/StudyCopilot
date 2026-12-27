"""Offline-first smoke test for internal StudyPilot agent orchestration."""

import argparse
import asyncio
from datetime import date, datetime, timezone
from pathlib import Path
import sys

PROJECT_ROOT = Path(__file__).resolve().parents[1]
if str(PROJECT_ROOT) not in sys.path:
    sys.path.insert(0, str(PROJECT_ROOT))

from app.ai.intent_classifier import AcademicIntentClassifier
from app.ai.tool_registry import ToolDefinition, ToolDispatcher, ToolRegistry, create_unavailable_tool_registry
from app.config import Settings
from app.schemas.ai_agent import (
    AgentIdentityContext,
    AssignmentCreateArgs,
    AssignmentToolOutput,
    StudentAgentContext,
    StudyPlanGenerateArgs,
    StudyPlanToolOutput,
)
from app.schemas.ai_intent import AcademicEntities, AcademicIntent, AcademicIntentResult
from app.services.ai_agent_orchestrator import AgentOrchestrator


class FixtureClassifier:
    """Offline synthetic fixture; never contacts an LLM."""

    def __init__(self):
        self.calls = 0

    async def classify(self, text, **kwargs):
        self.calls += 1
        if "assignment" in text.casefold():
            return AcademicIntentResult(
                intent=AcademicIntent.ADD_ASSIGNMENT,
                entities=AcademicEntities(
                    assignment_title="Artificial Intelligence coursework",
                    subject="Artificial Intelligence",
                    deadline_date=date(2026, 12, 30),
                ),
            )
        if "study" in text.casefold():
            return AcademicIntentResult(
                intent=AcademicIntent.GENERATE_STUDY_PLAN,
                entities=AcademicEntities(
                    available_study_minutes=180,
                    available_study_date=date(2026, 12, 30),
                ),
                context_required_information=["authorized_student_subjects"],
                action_ready=False,
            )
        return AcademicIntentResult(intent=AcademicIntent.UNKNOWN)


def mock_registry(calls):
    async def save_assignment(args, execution_context):
        calls.append(("assignment", execution_context.student_id))
        return AssignmentToolOutput(status="success", message="Mock assignment saved.")

    async def make_study_plan(args, execution_context):
        calls.append(("study_plan", execution_context.student_id))
        return StudyPlanToolOutput(status="success", message="Mock study plan prepared.")

    registry = ToolRegistry()
    registry.register(ToolDefinition(
        "add_assignment", AssignmentCreateArgs, AssignmentToolOutput,
        handler=save_assignment, mutating=True, mock_tool=True,
    ))
    registry.register(ToolDefinition(
        "generate_study_plan", StudyPlanGenerateArgs, StudyPlanToolOutput,
        handler=make_study_plan, mutating=True, mock_tool=True,
    ))
    return registry


def parse_args():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--live", action="store_true", help="send fixed synthetic prompts to configured Gemini")
    return parser.parse_args()


async def offline_smoke() -> int:
    calls = []
    classifier = FixtureClassifier()
    context = StudentAgentContext(
        student_id="synthetic-student-001",
        subjects=["Artificial Intelligence", "Machine Learning"],
        department="Synthetic Computing",
        semester=3,
        timezone="Asia/Kolkata",
    )

    class ContextFixture:
        async def get_context(self, student_id):
            assert student_id == context.student_id
            return context

    agent = AgentOrchestrator(
        classifier,
        ToolDispatcher(mock_registry(calls)),
        context_provider=ContextFixture(),
    )
    identity = AgentIdentityContext(
        scope_key="synthetic-scope-001", verified=True, student_id=context.student_id
    )

    help_result = await agent.handle("HELP", identity=identity, synthetic_input=True)
    assignment = await agent.handle(
        "Add the Artificial Intelligence assignment due next week",
        identity=identity,
        synthetic_input=True,
    )
    assignment_done = await agent.handle("CONFIRM", identity=identity, synthetic_input=True)
    plan = await agent.handle(
        "I have three hours to study tomorrow",
        identity=identity,
        synthetic_input=True,
    )
    plan_done = await agent.handle("CONFIRM", identity=identity, synthetic_input=True)

    checks = {
        "deterministic_help": help_result.status == "deterministic",
        "assignment_confirmation": assignment.status == "confirmation_required",
        "assignment_tool_success": assignment_done.tool_status == "success",
        "study_plan_confirmation": plan.status == "confirmation_required",
        "study_plan_tool_success": plan_done.tool_status == "success",
        "only_confirmed_mock_tools_ran": len(calls) == 2 and all(row[1] == context.student_id for row in calls),
        "help_bypassed_classifier": classifier.calls == 2,
    }
    for name, passed in checks.items():
        print(f"{'PASS' if passed else 'FAIL'} | {name}")
    print(f"Offline agent smoke: {sum(checks.values())}/{len(checks)} passed; mock calls={len(calls)}")
    return 0 if all(checks.values()) else 1


async def live_synthetic_smoke(config: Settings) -> int:
    if not config.ai_enabled or config.ai_test_mode or not config.ai_configuration_ready():
        print("Live agent test requires AI_ENABLED=true, AI_TEST_MODE=false and a configured Gemini key/model.")
        return 2
    confirmation = input("This sends only fixed synthetic prompts to Gemini. Type SEND SYNTHETIC AGENT PROMPTS: ")
    if confirmation != "SEND SYNTHETIC AGENT PROMPTS":
        print("Live synthetic test was not confirmed.")
        return 2

    from app.ai.gemini_provider import GeminiAIProvider

    provider = GeminiAIProvider(config)
    classifier = AcademicIntentClassifier(provider, config=config)

    class SyntheticLiveContext:
        async def get_context(self, student_id):
            return StudentAgentContext(
                student_id=student_id,
                subjects=["Artificial Intelligence", "Computer Vision"],
                department="Synthetic Department",
                semester=2,
                timezone="UTC",
            )

    agent = AgentOrchestrator(
        classifier,
        ToolDispatcher(create_unavailable_tool_registry()),
        context_provider=SyntheticLiveContext(),
    )
    identity = AgentIdentityContext(
        scope_key="synthetic-live-scope", verified=True, student_id="synthetic-live-student"
    )
    examples = [
        ("What is photosynthesis?", AcademicIntent.ACADEMIC_QUESTION),
        ("Add my AI assignment for tomorrow.", AcademicIntent.ADD_ASSIGNMENT),
        ("My Computer Vision exam is next Friday.", AcademicIntent.ADD_EXAM),
        ("Record my Computer Vision exam tomorrow.", AcademicIntent.ADD_EXAM),
        ("What exams do I have next week?", AcademicIntent.VIEW_EXAMS),
        ("Show my upcoming exams.", AcademicIntent.VIEW_EXAMS),
        ("I can study for three hours today.", AcademicIntent.GENERATE_STUDY_PLAN),
        ("Mark my assignment as completed.", AcademicIntent.COMPLETE_TASK),
        ("Write a fantasy poem about a dragon.", AcademicIntent.OUT_OF_SCOPE),
    ]
    failures = 0
    try:
        for text, expected_intent in examples:
            result = await agent.handle(text, identity=identity, synthetic_input=True)
            ok = result.intent == expected_intent.value
            failures += int(not ok)
            print(
                f"{'PASS' if ok else 'FAIL'} | expected={expected_intent.value} "
                f"actual={result.intent or 'none'} agent_status={result.status} "
                f"tool_status={result.tool_status or 'none'}"
            )
    finally:
        await provider.close()
    print(f"Live synthetic agent smoke: {len(examples) - failures}/{len(examples)} completed")
    return 0 if failures == 0 else 1


async def main() -> int:
    args = parse_args()
    if args.live:
        return await live_synthetic_smoke(Settings())
    return await offline_smoke()


if __name__ == "__main__":
    raise SystemExit(asyncio.run(main()))

