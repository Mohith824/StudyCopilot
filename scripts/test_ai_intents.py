"""Offline-first smoke test for synthetic academic intent examples."""

import argparse
import asyncio
from datetime import datetime, timezone
from pathlib import Path
import sys

PROJECT_ROOT = Path(__file__).resolve().parents[1]
if str(PROJECT_ROOT) not in sys.path:
    sys.path.insert(0, str(PROJECT_ROOT))

from app.ai.intent_classifier import AcademicIntentClassifier
from app.ai.provider import GeneratedStructured
from app.config import Settings
from app.schemas.ai_intent import AcademicEntities, AcademicIntent, AcademicIntentResult

EXAMPLES = [
    ("Hello", AcademicIntent.GREETING, True),
    ("HELP", AcademicIntent.HELP, True),
    ("What is photosynthesis?", AcademicIntent.ACADEMIC_QUESTION, True),
    ("Add my AI assignment for tomorrow.", AcademicIntent.ADD_ASSIGNMENT, True),
    ("I have a Computer Vision exam next Friday.", AcademicIntent.ADD_EXAM, True),
    ("I can study for three hours today.", AcademicIntent.GENERATE_STUDY_PLAN, False),
    ("Mark my assignment as completed.", AcademicIntent.COMPLETE_TASK, False),
    ("Write a fantasy poem about a dragon.", AcademicIntent.OUT_OF_SCOPE, True),
]


class OfflineMockProvider:
    """Deterministic synthetic provider used only by the default offline run."""

    provider_name = "offline-mock"

    async def generate_text(self, *args, **kwargs):
        raise AssertionError("offline smoke test expects structured classification")

    async def generate_structured(self, prompt, *, schema, **kwargs):
        if "What is photosynthesis?" in prompt:
            result = AcademicIntentResult(intent=AcademicIntent.ACADEMIC_QUESTION, entities=AcademicEntities(subject="biology"))
        elif "Add my AI assignment" in prompt:
            result = AcademicIntentResult(intent=AcademicIntent.ADD_ASSIGNMENT, entities=AcademicEntities(subject="AI", assignment_title="AI assignment"))
        elif "Computer Vision exam" in prompt:
            result = AcademicIntentResult(intent=AcademicIntent.ADD_EXAM, entities=AcademicEntities(subject="Computer Vision", exam_name="Computer Vision"))
        elif "study for three hours" in prompt:
            result = AcademicIntentResult(intent=AcademicIntent.GENERATE_STUDY_PLAN, entities=AcademicEntities(available_study_minutes=180))
        elif "Mark my assignment" in prompt:
            result = AcademicIntentResult(intent=AcademicIntent.COMPLETE_TASK)
        elif "fantasy poem" in prompt:
            result = AcademicIntentResult(intent=AcademicIntent.OUT_OF_SCOPE)
        else:
            result = AcademicIntentResult(intent=AcademicIntent.UNKNOWN)
        return GeneratedStructured(schema.model_validate(result), self.provider_name, "offline-fixture")


def parse_args():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--live", action="store_true", help="send only the synthetic examples to configured Gemini")
    parser.add_argument("--debug", action="store_true", help="show sanitized classification failure categories")
    return parser.parse_args()


async def run_live(config: Settings) -> tuple[AcademicIntentClassifier, object]:
    if not config.ai_enabled:
        raise RuntimeError("AI_ENABLED must be true for --live")
    if config.ai_test_mode:
        raise RuntimeError("AI_TEST_MODE must be false for --live")
    if not config.ai_configuration_ready():
        raise RuntimeError("GEMINI_API_KEY and Gemini model configuration are required for --live")
    print("This sends eight synthetic example prompts to Gemini. No WhatsApp or database calls are made.")
    confirmation = input("Type SEND SYNTHETIC PROMPTS TO GEMINI to continue: ")
    if confirmation != "SEND SYNTHETIC PROMPTS TO GEMINI":
        raise RuntimeError("live smoke test was not confirmed")
    from app.ai.gemini_provider import GeminiAIProvider

    provider = GeminiAIProvider(config)
    return AcademicIntentClassifier(provider, config=config), provider


async def main() -> int:
    args = parse_args()
    if args.live:
        config = Settings()
        try:
            classifier, provider = await run_live(config)
        except Exception as exc:
            if args.debug:
                category = "live_test_setup_failure"
                if "confirm" in str(exc).lower():
                    category = "live_test_not_confirmed"
                elif "AI_ENABLED" in str(exc) or "AI_TEST_MODE" in str(exc):
                    category = "live_test_configuration_failure"
                print(f"DEBUG | provider_failure={category} http_status=none")
            else:
                print("Live smoke test could not start. Use --debug for a sanitized reason category.")
            return 2
    else:
        config = Settings(_env_file=None, ai_enabled=True, ai_test_mode=True)
        provider = OfflineMockProvider()
        classifier = AcademicIntentClassifier(provider, config=config)

    passed = 0
    try:
        readiness_passed = 0
        for prompt, expected, expected_ready in EXAMPLES:
            result = await classifier.classify(
                prompt,
                student_timezone="UTC",
                reference_now=datetime(2026, 12, 26, tzinfo=timezone.utc),
                synthetic_input=True,
            )
            actual = result.intent
            ok = actual == expected
            passed += int(ok)
            readiness_ok = result.action_ready is expected_ready
            readiness_passed += int(readiness_ok)
            print(
                f"{'PASS' if ok else 'FAIL'} intent | expected={expected.value} actual={actual.value}"
                f" | {'PASS' if readiness_ok else 'FAIL'} readiness expected={expected_ready} "
                f"actual={result.action_ready} clarification={result.clarification_needed}"
                f" context_gaps={','.join(result.context_required_information) or 'none'} | {prompt}"
            )
            if args.debug:
                if result.provider_error_category:
                    status = result.provider_http_status if result.provider_http_status is not None else "none"
                    print(
                        "DEBUG | provider_failure="
                        f"{result.provider_error_category} http_status={status}"
                    )
                elif actual == AcademicIntent.UNKNOWN and result.classification_source == "ai":
                    print("DEBUG | classification=legitimate_unknown provider_failure=none")
                elif result.classification_source == "offline_fallback":
                    print("DEBUG | classification=offline_fallback provider_failure=none")
                else:
                    print(f"DEBUG | classification_source={result.classification_source} provider_failure=none")
    finally:
        close = getattr(provider, "close", None)
        if close is not None:
            await close()
    print(f"Summary: {passed}/{len(EXAMPLES)} passed")
    print(f"Readiness: {readiness_passed}/{len(EXAMPLES)} passed")
    return 0 if passed == len(EXAMPLES) and readiness_passed == len(EXAMPLES) else 1


if __name__ == "__main__":
    raise SystemExit(asyncio.run(main()))
