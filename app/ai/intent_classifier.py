"""Deterministic command boundary and academic intent classification."""

import re
from datetime import date, datetime, timedelta, timezone
from typing import Callable
from zoneinfo import ZoneInfo, ZoneInfoNotFoundError

from pydantic import ValidationError

from app.ai.errors import AIError, AIInvalidResponseError, AIRoutingBoundaryError
from app.ai.prompts import INTENT_SYSTEM_INSTRUCTION, build_intent_prompt
from app.ai.provider import AIProvider
from app.config import Settings, settings
from app.schemas.ai_intent import AcademicEntities, AcademicIntent, AcademicIntentResult

COMMANDS = {
    "REGISTER": "REGISTER",
    "CONFIRM": "CONFIRM",
    "CANCEL": "CANCEL",
    "RESTART": "RESTART",
    "HELP": "HELP",
    "STOP": "STOP",
    "START": "START",
}
GREETING_RE = re.compile(r"^(hi|hello|hey|good morning|good afternoon|good evening)[!. ]*$", re.I)
WEEKDAY_NAMES = ("monday", "tuesday", "wednesday", "thursday", "friday", "saturday", "sunday")
RELATIVE_DATE_RE = re.compile(r"\b(today|tomorrow|next\s+(?:monday|tuesday|wednesday|thursday|friday|saturday|sunday))\b", re.I)
EXPLICIT_TIME_RE = re.compile(
    r"\b(?:[01]?\d|2[0-3]):[0-5]\d\b|"
    r"\b(?:1[0-2]|0?[1-9])\s*(?:a\.?m\.?|p\.?m\.?)\b|"
    r"\b(?:noon|midnight)\b|\b\d{1,2}\s+o['’]?clock\b",
    re.I,
)
SUBJECT_ABBREVIATIONS = {
    "AI": "Artificial Intelligence",
    "ML": "Machine Learning",
    "CV": "Computer Vision",
    "NLP": "Natural Language Processing",
}
SUBJECT_INTENTS = {
    AcademicIntent.ACADEMIC_QUESTION,
    AcademicIntent.ADD_ASSIGNMENT,
    AcademicIntent.UPDATE_ASSIGNMENT,
    AcademicIntent.ADD_EXAM,
    AcademicIntent.UPDATE_EXAM,
    AcademicIntent.GENERATE_STUDY_PLAN,
    AcademicIntent.UPDATE_STUDY_PREFERENCES,
}


class AcademicIntentClassifier:
    """Classifies academic requests; no database or task executor is available."""

    def __init__(
        self,
        provider: AIProvider | None = None,
        *,
        config: Settings = settings,
        provider_factory: Callable[[Settings], AIProvider] | None = None,
        clock: Callable[[], datetime] | None = None,
    ):
        self.provider = provider
        self.config = config
        self.provider_factory = provider_factory
        self.clock = clock or (lambda: datetime.now(timezone.utc))

    async def classify(
        self,
        text: str,
        *,
        student_timezone: str | None = None,
        active_registration: bool = False,
        reference_now: datetime | None = None,
        synthetic_input: bool = False,
        external_data_authorized: bool | None = None,
        authorized_student_subjects: list[str] | None = None,
    ) -> AcademicIntentResult:
        clean = text.strip() if isinstance(text, str) else ""
        command = COMMANDS.get(clean.rstrip("!.? ").upper())
        if active_registration:
            return AcademicIntentResult(
                intent=AcademicIntent.UNKNOWN,
                classification_source="registration_service",
                deterministic_command=command,
                fallback_message="This message belongs to the active registration workflow.",
            )
        if command:
            return AcademicIntentResult(
                intent=AcademicIntent.HELP if command == "HELP" else AcademicIntent.UNKNOWN,
                classification_source="deterministic",
                deterministic_command=command,
            )
        if GREETING_RE.fullmatch(clean):
            return AcademicIntentResult(intent=AcademicIntent.GREETING, classification_source="deterministic")
        if clean.casefold() in {"what can you do", "what can you help with", "help me"}:
            return AcademicIntentResult(intent=AcademicIntent.HELP, classification_source="deterministic")
        if not clean:
            return self._clarification("Please send a short academic request.", "message")
        if len(clean) > 5000:
            return self._clarification("Please shorten that request so I can classify it safely.", "message")
        if not self.config.ai_enabled:
            return AcademicIntentResult(
                intent=AcademicIntent.UNKNOWN,
                classification_source="offline_fallback",
                fallback_message="AI classification is unavailable. I can still help with registration and deterministic commands.",
            )
        if external_data_authorized is False and not synthetic_input:
            return AcademicIntentResult(
                intent=AcademicIntent.UNKNOWN,
                classification_source="offline_fallback",
                fallback_message="External AI classification is not authorized for this request.",
            )
        if external_data_authorized is True and not self.config.whatsapp_agent_external_ai_enabled:
            return AcademicIntentResult(
                intent=AcademicIntent.UNKNOWN,
                classification_source="offline_fallback",
                fallback_message="External WhatsApp AI is not enabled.",
            )
        if external_data_authorized is None and not self.config.ai_test_mode and not synthetic_input:
            return AcademicIntentResult(
                intent=AcademicIntent.UNKNOWN,
                classification_source="offline_fallback",
                fallback_message="External AI classification is restricted to explicitly supplied synthetic text.",
            )

        try:
            zone = ZoneInfo(student_timezone or "UTC")
        except (ZoneInfoNotFoundError, ValueError):
            return self._clarification("Which valid timezone should I use to interpret the date?", "student_timezone")
        reference = reference_now or self.clock()
        if reference.tzinfo is None or reference.utcoffset() is None:
            return self._clarification("I need a timezone-aware reference time to interpret dates.", "student_timezone")
        local_reference = reference.astimezone(zone)
        relative = self._resolve_relative_date(clean, local_reference)
        if relative == "ambiguous":
            return self._clarification("Which date do you mean? I found more than one relative date.", "date")

        provider = self.provider
        try:
            if provider is None:
                provider = self._make_provider()
                self.provider = provider
            prompt = build_intent_prompt(
                clean,
                local_date=local_reference.date().isoformat(),
                local_time=local_reference.strftime("%H:%M"),
                timezone_name=str(zone),
            )
            generated = await provider.generate_structured(
                prompt,
                schema=AcademicIntentResult,
                system_instruction=INTENT_SYSTEM_INSTRUCTION,
                max_output_tokens=self.config.ai_max_output_tokens,
            )
            result = AcademicIntentResult.model_validate(generated.value)
            result = result.model_copy(
                update={
                    "classification_source": "ai",
                    "deterministic_command": None,
                    "fallback_message": None,
                }
            )
            result = self._resolve_explicit_subject_abbreviation(
                clean, result, authorized_student_subjects
            )
            result = self._remove_unstated_exact_times(clean, result)
            result = self._apply_relative_date(result, relative, str(zone))
            return self._enforce_required_entities(result)
        except AIError as exc:
            category = exc.code
            if isinstance(exc, AIInvalidResponseError) and exc.status_code is None:
                category = "response_validation_failure"
            return self._unavailable_result(category, exc.status_code)
        except (ValidationError, ValueError, TypeError):
            return self._unavailable_result("response_validation_failure")
        except Exception:
            return self._unavailable_result("unexpected_provider_failure")

    def _make_provider(self) -> AIProvider:
        if self.provider_factory is not None:
            return self.provider_factory(self.config)
        from app.ai.gemini_provider import GeminiAIProvider

        return GeminiAIProvider(self.config)

    @staticmethod
    def _resolve_relative_date(text: str, local_reference: datetime) -> date | str | None:
        matches = list(RELATIVE_DATE_RE.finditer(text))
        if not matches:
            return None
        expressions = {match.group(0).casefold() for match in matches}
        if len(expressions) != 1:
            return "ambiguous"
        expression = next(iter(expressions))
        if expression == "today":
            return local_reference.date()
        if expression == "tomorrow":
            return local_reference.date() + timedelta(days=1)
        day_name = expression.split()[-1]
        target_weekday = WEEKDAY_NAMES.index(day_name)
        days_ahead = (target_weekday - local_reference.weekday()) % 7
        return local_reference.date() + timedelta(days=days_ahead or 7)

    @staticmethod
    def _apply_relative_date(
        result: AcademicIntentResult,
        relative: date | str | None,
        timezone_name: str,
    ) -> AcademicIntentResult:
        if relative is None or relative == "ambiguous":
            return result
        entities = result.entities.model_copy(deep=True)
        entities.student_timezone = timezone_name
        if result.intent in {
            AcademicIntent.ADD_EXAM, AcademicIntent.VIEW_EXAMS, AcademicIntent.UPDATE_EXAM
        }:
            entities.exam_date = relative
        elif result.intent == AcademicIntent.SET_REMINDER:
            entities.reminder_date = relative
        elif result.intent == AcademicIntent.GENERATE_STUDY_PLAN:
            entities.available_study_date = relative
        elif result.intent == AcademicIntent.RESCHEDULE_STUDY_PLAN:
            entities.study_date = relative
        elif result.intent == AcademicIntent.UPDATE_STUDY_PREFERENCES:
            entities.available_study_date = relative
        else:
            entities.deadline_date = relative
        return result.model_copy(update={"entities": entities})

    @staticmethod
    def _enforce_required_entities(result: AcademicIntentResult) -> AcademicIntentResult:
        entities = result.entities
        required: list[tuple[bool, str]] = []
        if result.intent == AcademicIntent.CREATE_TASK:
            required.append((bool(entities.task_title), "task_title"))
        elif result.intent in {AcademicIntent.UPDATE_TASK, AcademicIntent.COMPLETE_TASK, AcademicIntent.DELETE_TASK}:
            required.append((bool(entities.task_reference or entities.task_title), "task_reference"))
        elif result.intent == AcademicIntent.ADD_ASSIGNMENT:
            required.extend(((bool(entities.assignment_title), "assignment_title"), (bool(entities.subject), "subject")))
        elif result.intent == AcademicIntent.UPDATE_ASSIGNMENT:
            required.append((bool(entities.assignment_reference or entities.task_reference), "assignment_reference"))
            has_change = any((
                entities.assignment_title, entities.subject, entities.deadline_date,
                entities.deadline_time, entities.duration_minutes, entities.priority,
            ))
            required.append((bool(has_change), "assignment_update_details"))
        elif result.intent == AcademicIntent.ADD_EXAM:
            required.extend((
                (bool(entities.exam_name or entities.subject), "exam_name_or_subject"),
                (entities.exam_date is not None, "exam_date"),
            ))
        elif result.intent == AcademicIntent.UPDATE_EXAM:
            required.append((bool(entities.exam_reference or entities.exam_name or entities.subject), "exam_reference"))
            has_change = any((
                entities.exam_title, entities.subject, entities.exam_date, entities.exam_time,
                entities.syllabus_topics, entities.estimated_preparation_minutes,
                entities.preparation_status,
            ))
            required.append((bool(has_change), "exam_update_details"))
        elif result.intent == AcademicIntent.DELETE_EXAM:
            required.append((bool(entities.exam_reference or entities.exam_name or entities.subject), "exam_reference"))
        elif result.intent == AcademicIntent.SET_REMINDER:
            required.append((bool(entities.task_reference or entities.task_title), "task_reference"))
            required.append((bool(entities.reminder_at or (entities.reminder_date and entities.reminder_time)), "reminder_date_and_time"))
        elif result.intent == AcademicIntent.RESCHEDULE_STUDY_PLAN:
            required.append((bool(entities.study_session_reference or entities.study_date), "study_session_or_date"))
            required.append((bool(entities.time_of_day), "time_of_day"))
        elif result.intent == AcademicIntent.UPDATE_STUDY_PREFERENCES:
            required.append((bool(entities.preference_name and entities.preference_value), "preference_name_and_value"))
        missing = list(result.missing_required_information)
        context_required = list(result.context_required_information)
        if (
            result.intent == AcademicIntent.CLARIFICATION_REQUIRED
            and bool(result.missing_required_information)
            and all(item.casefold() in {"subject", "subjects", "student_subjects"} for item in result.missing_required_information)
            and (entities.available_study_minutes is not None or entities.available_study_date is not None)
        ):
            result = result.model_copy(update={"intent": AcademicIntent.GENERATE_STUDY_PLAN})
        if result.intent == AcademicIntent.GENERATE_STUDY_PLAN:
            missing = [item for item in missing if item.casefold() not in {"subject", "subjects", "student_subjects"}]
            if not entities.subject and "authorized_student_subjects" not in context_required:
                context_required.append("authorized_student_subjects")
        for present, name in required:
            if not present and name not in missing:
                missing.append(name)

        clarify = bool(missing) or result.intent == AcademicIntent.CLARIFICATION_REQUIRED or (
            result.clarification_needed and result.intent != AcademicIntent.GENERATE_STUDY_PLAN
        )
        question = result.clarification_question if clarify else None
        if clarify and not question:
            question = "What detail should I use before preparing this request?"
        return result.model_copy(update={
            "missing_required_information": missing,
            "context_required_information": context_required,
            "clarification_needed": clarify,
            "clarification_question": question,
            "action_ready": not clarify and not context_required,
        })

    @classmethod
    def _resolve_explicit_subject_abbreviation(
        cls,
        text: str,
        result: AcademicIntentResult,
        authorized_student_subjects: list[str] | None,
    ) -> AcademicIntentResult:
        """Preserve explicit abbreviations; use supplied authorized context to expand uniquely."""
        if result.intent not in SUBJECT_INTENTS:
            return result
        mentioned = list(dict.fromkeys(
            match.upper() for match in re.findall(r"(?<!\w)(AI|ML|CV|NLP)(?!\w)", text, re.I)
        ))
        if not mentioned:
            return result
        entities = result.entities.model_copy(deep=True)
        current = (entities.subject or "").strip()
        current_folded = current.casefold()
        context = [subject.strip() for subject in (authorized_student_subjects or []) if subject.strip()]
        mentioned = [
            abbreviation for abbreviation in mentioned
            if cls._subject_context_signal(text, abbreviation)
            or current.upper() == abbreviation
            or current_folded == SUBJECT_ABBREVIATIONS[abbreviation].casefold()
        ]
        if not mentioned:
            return result
        if len(mentioned) > 1:
            if current.upper() in mentioned:
                mentioned = [current.upper()]
            else:
                return cls._subject_clarification(result, "Which subject abbreviation did you mean?")
        abbreviation = mentioned[0]
        expansion = SUBJECT_ABBREVIATIONS[abbreviation]
        current_matches = not current or current.upper() == abbreviation or current_folded == expansion.casefold()
        if not current_matches:
            return result

        matches = [subject for subject in context if cls._subject_context_matches(subject, abbreviation)]
        if len(matches) > 1:
            return cls._subject_clarification(result, f"Which course did you mean by {abbreviation}?")
        entities.subject = matches[0] if len(matches) == 1 else (current or abbreviation)
        return result.model_copy(update={"entities": entities})

    @staticmethod
    def _subject_context_signal(text: str, abbreviation: str) -> bool:
        token = re.escape(abbreviation)
        academic_noun = r"(?:assignment|coursework|homework|course|class|exam|test|subject|topic|module|lecture|project)"
        return bool(
            re.search(rf"\b{token}\s+{academic_noun}\b", text, re.I)
            or re.search(rf"\b{academic_noun}\s+(?:in|for|on|about|with)\s+{token}\b", text, re.I)
            or re.search(rf"\b(?:study|studying|revise|revising|review|reviewing|learn|learning)\s+(?:for\s+)?{token}\b", text, re.I)
            or re.search(rf"\b(?:in|for|on|about|with)\s+{token}\b", text, re.I)
        )

    @staticmethod
    def _subject_context_matches(subject: str, abbreviation: str) -> bool:
        clean = subject.strip()
        if clean.upper() == abbreviation:
            return True
        if clean.casefold() == SUBJECT_ABBREVIATIONS[abbreviation].casefold():
            return True
        if re.match(rf"^{re.escape(abbreviation)}(?:\b|\s)", clean, re.I):
            return True
        words = re.findall(r"[A-Za-z]+", clean)
        acronym = "".join(word[0].upper() for word in words if word.casefold() not in {"and", "of", "the"})
        return acronym == abbreviation

    @staticmethod
    def _subject_clarification(result: AcademicIntentResult, question: str) -> AcademicIntentResult:
        missing = list(result.missing_required_information)
        if "subject" not in missing:
            missing.append("subject")
        return result.model_copy(update={
            "missing_required_information": missing,
            "clarification_needed": True,
            "clarification_question": question,
            "action_ready": False,
        })

    @staticmethod
    def _remove_unstated_exact_times(text: str, result: AcademicIntentResult) -> AcademicIntentResult:
        """Do not accept model-supplied clock times absent an explicit user time."""
        if EXPLICIT_TIME_RE.search(text):
            return result
        entities = result.entities
        if not any((entities.deadline_time, entities.exam_time, entities.reminder_time, entities.reminder_at)):
            return result
        clean_entities = entities.model_copy(update={
            "deadline_time": None,
            "exam_time": None,
            "reminder_time": None,
            "reminder_at": None,
        })
        return result.model_copy(update={"entities": clean_entities})

    @staticmethod
    def _clarification(question: str, missing: str) -> AcademicIntentResult:
        return AcademicIntentResult(
            intent=AcademicIntent.CLARIFICATION_REQUIRED,
            missing_required_information=[missing],
            clarification_needed=True,
            clarification_question=question,
            action_ready=False,
            classification_source="offline_fallback",
        )

    @staticmethod
    def _unavailable_result(
        category: str = "provider_unavailable",
        status_code: int | None = None,
    ) -> AcademicIntentResult:
        return AcademicIntentResult(
            intent=AcademicIntent.UNKNOWN,
            classification_source="offline_fallback",
            fallback_message="I couldn't classify that request right now. Please try again later or send HELP.",
            provider_error_category=category,
            provider_http_status=status_code,
        )
