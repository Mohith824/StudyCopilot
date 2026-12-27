"""Deterministic, internally callable conversational student registration."""

import re
from datetime import time

from pydantic import ValidationError

from app.schemas.student import StudentCreate, StudentPreferences
from app.schemas.student_registration import StudentRegistrationResult
from app.schemas.whatsapp import StoredWhatsAppIncomingMessage
from app.schemas.whatsapp_conversation import (
    ConversationState,
    TemporaryRegistrationData,
    WhatsAppConversation,
)
from app.services.phone_normalization import normalize_phone
from app.services.student_identification_service import StudentIdentificationResult
from app.services.student_service import DuplicatePhone, StudentService
from app.services.whatsapp_conversation_service import (
    ConcurrentConversationUpdate,
    ConversationError,
    ConversationExpired,
    ConversationStateService,
    DuplicateConversationMessage,
    InvalidConversationTransition,
    MissingConversationIdentity,
)

HELP_TEXT = (
    "I can collect your name, department, semester, subjects, and study preferences, "
    "then show a summary before creating a profile. Send REGISTER to give consent and begin. "
    "You can send HELP, RESTART, or CANCEL at any time."
)
IDENTITY_BLOCKED_TEXT = (
    "I can't safely verify this sender for registration. Please complete account verification "
    "through the approved support process before continuing."
)
REGISTRATION_STARTED_TEXT = (
    "Let's set up your student profile. Your answers will be saved temporarily during registration. "
    "I'll ask for your name, department, semester, subjects, and study preferences, then show a summary. "
    "The permanent student profile is created only after you reply CONFIRM. What name should I use?"
)


class StudentRegistrationService:
    """Collect and validate details, persisting progress but never sending replies."""

    def __init__(self, conversations: ConversationStateService, students: StudentService):
        self.conversations = conversations
        self.students = students

    async def process_message(
        self,
        message: StoredWhatsAppIncomingMessage,
        identification: StudentIdentificationResult | None,
        conversation: WhatsAppConversation | None = None,
    ) -> StudentRegistrationResult:
        text = (message.text_content or "").strip()
        command = text.upper()
        message_id = message.whatsapp_message_id

        if command == "HELP":
            return self._result(conversation, conversation.current_state if conversation else None, HELP_TEXT)

        if message.identity_conflict:
            return self._result(conversation, conversation.current_state if conversation else None, IDENTITY_BLOCKED_TEXT)
        if (
            identification is None
            or identification.status in {"missing_sender_identity", "identity_conflict_or_ambiguity"}
        ):
            return self._result(conversation, conversation.current_state if conversation else None, IDENTITY_BLOCKED_TEXT)

        if not message.sender_phone_number or not self._valid_sender_phone(message.sender_phone_number):
            return self._result(
                conversation,
                conversation.current_state if conversation else None,
                "Registration needs a valid phone number from this message. I can't use a business-scoped ID as a phone number.",
            )
        try:
            message_identity = self.conversations.identity_for_message(message, identification)
            if conversation is not None and not self._same_identity(conversation, message_identity):
                return self._result(None, None, IDENTITY_BLOCKED_TEXT)
            persisted_conversation = await self.conversations.find_for_message(
                message,
                message_id=message_id,
                identification=identification,
            )
            if persisted_conversation is not None:
                conversation = persisted_conversation
        except MissingConversationIdentity:
            return self._result(None, None, IDENTITY_BLOCKED_TEXT)
        except ConversationError:
            return self._result(None, None, IDENTITY_BLOCKED_TEXT)

        if conversation is not None:
            identity = self.conversations.identity_for_message(message, identification)
            if not self._same_identity(conversation, identity) or not self._same_bound_phone(conversation, message):
                return self._result(conversation, conversation.current_state, IDENTITY_BLOCKED_TEXT)

        if conversation is not None and conversation.current_state == ConversationState.COMPLETED:
            if (
                command == "CONFIRM"
                and message_id == conversation.finalization_message_id
                and conversation.finalization_status == "completed"
            ):
                return await self._completed_confirmation_replay(conversation, message, identification)
            if self._is_duplicate(conversation, message_id):
                return self._result(conversation, ConversationState.COMPLETED, "That registration message was already handled.", registration_completed=True)

        if conversation is not None and conversation.finalization_status == "in_progress":
            if command == "CONFIRM":
                return await self._recover_finalization(conversation, message, identification)
            return self._result(
                conversation,
                conversation.current_state,
                "Registration confirmation is being safely finalized. Please try CONFIRM again shortly.",
            )

        if conversation is not None and self._is_duplicate(conversation, message_id):
            return await self._duplicate_result(conversation, message_id)
        if conversation is not None and not conversation.is_active:
            conversation = None

        if identification.status == "existing_student_profile_match":
            return self._result(
                conversation,
                conversation.current_state if conversation else None,
                "I can't continue registration until ownership of the existing account is verified. "
                "No profile information has been accessed or changed.",
            )

        if command == "CANCEL":
            if conversation is None:
                return self._result(None, None, "There is no active registration to cancel. Send REGISTER to begin.")
            try:
                reply = "Registration cancelled. Your temporary details were cleared."
                cancelled = await self.conversations.cancel(
                    conversation,
                    message_id=message_id,
                    reply_text=reply,
                    message_timestamp=message.original_message_timestamp,
                )
            except ConversationError:
                return self._result(conversation, conversation.current_state, "I couldn't update that conversation. Please try again.")
            return self._result(cancelled, conversation.current_state, reply)

        if command == "RESTART":
            if conversation is None:
                return self._result(None, None, "There is no active registration to restart. Send REGISTER to begin.")
            try:
                reply = "Registration was reset and temporary details were cleared. Send REGISTER to begin again."
                reset = await self.conversations.reset(
                    conversation,
                    message_id=message_id,
                    reply_text=reply,
                    message_timestamp=message.original_message_timestamp,
                )
            except ConversationError:
                return self._result(conversation, conversation.current_state, "I couldn't reset that conversation. Please try again.")
            return self._result(
                reset,
                conversation.current_state,
                reply,
            )

        if conversation is None:
            if command != "REGISTER":
                return self._result(None, None, "Send REGISTER to begin student registration, or HELP for details.")
            try:
                conversation, _ = await self.conversations.get_or_create_for_message(
                    message,
                    identification=identification,
                )
            except ConversationError:
                return self._result(None, None, IDENTITY_BLOCKED_TEXT)

        if command == "REGISTER":
            if conversation.current_state != ConversationState.NEW:
                return self._result(
                    conversation,
                    conversation.current_state,
                    "A registration is already in progress. Continue with the requested information, or send RESTART.",
                )
            try:
                started = await self.conversations.advance(
                    conversation,
                    message_id=message_id,
                    next_state=ConversationState.AWAITING_NAME,
                    reply_text=REGISTRATION_STARTED_TEXT,
                    message_timestamp=message.original_message_timestamp,
                )
            except DuplicateConversationMessage:
                return await self._duplicate_result(conversation, message_id)
            except ConversationError:
                return self._result(conversation, conversation.current_state, "I couldn't start registration. Please send REGISTER again.")
            return self._result(started, conversation.current_state, REGISTRATION_STARTED_TEXT)

        if not text:
            return self._result(conversation, conversation.current_state, self._prompt_for_state(conversation))

        if conversation.current_state == ConversationState.NEW:
            return self._result(conversation, conversation.current_state, "Send REGISTER when you're ready to begin.")
        if conversation.current_state == ConversationState.AWAITING_NAME:
            return await self._collect_name(conversation, message_id, text, message.sender_phone_number, message.original_message_timestamp)
        if conversation.current_state == ConversationState.AWAITING_DEPARTMENT:
            return await self._collect_department(conversation, message_id, text, message.sender_phone_number, message.original_message_timestamp)
        if conversation.current_state == ConversationState.AWAITING_SEMESTER:
            return await self._collect_semester(conversation, message_id, text, message.sender_phone_number, message.original_message_timestamp)
        if conversation.current_state == ConversationState.AWAITING_SUBJECTS:
            return await self._collect_subjects(conversation, message_id, text, message.sender_phone_number, message.original_message_timestamp)
        if conversation.current_state == ConversationState.AWAITING_STUDY_PREFERENCES:
            return await self._collect_preferences(conversation, message_id, text, message.sender_phone_number, message.original_message_timestamp)
        if conversation.current_state == ConversationState.AWAITING_CONFIRMATION:
            if command == "CONFIRM":
                return await self._finalize(conversation, message, identification)
            return self._result(
                conversation,
                conversation.current_state,
                "Reply CONFIRM to create the profile, RESTART to clear the temporary details, or CANCEL to stop.",
            )
        return self._result(conversation, conversation.current_state, "This registration is no longer active. Send REGISTER to begin again.")

    async def _collect_name(self, conversation, message_id, text, phone, message_timestamp):
        try:
            candidate = self._candidate(phone, name=text)
        except ValidationError:
            return self._result(conversation, conversation.current_state, "Please enter a nonblank name of at most 100 characters.")
        data = conversation.temporary_registration_data.model_copy(update={"name": candidate.name})
        return await self._advance(
            conversation, message_id, ConversationState.AWAITING_DEPARTMENT, data,
            "Thanks. What is your department? Enter a nonblank department name.",
            message_timestamp=message_timestamp,
        )

    async def _collect_department(self, conversation, message_id, text, phone, message_timestamp):
        try:
            candidate = self._candidate(phone, department=text)
        except ValidationError:
            return self._result(conversation, conversation.current_state, "Please enter a nonblank department name of at most 100 characters.")
        data = conversation.temporary_registration_data.model_copy(update={"department": candidate.department})
        return await self._advance(
            conversation, message_id, ConversationState.AWAITING_SEMESTER, data,
            "Which semester are you in? Enter a whole number from 1 to 12.",
            message_timestamp=message_timestamp,
        )

    async def _collect_semester(self, conversation, message_id, text, phone, message_timestamp):
        if not re.fullmatch(r"\d+", text):
            return self._result(conversation, conversation.current_state, "Please enter a whole number from 1 to 12 for your semester.")
        try:
            candidate = self._candidate(phone, semester=int(text))
        except (ValidationError, ValueError):
            return self._result(conversation, conversation.current_state, "Semester must be a whole number from 1 to 12.")
        data = conversation.temporary_registration_data.model_copy(update={"semester": candidate.semester})
        return await self._advance(
            conversation, message_id, ConversationState.AWAITING_SUBJECTS, data,
            "List your subjects separated by commas. You can enter one or more subjects.",
            message_timestamp=message_timestamp,
        )

    async def _collect_subjects(self, conversation, message_id, text, phone, message_timestamp):
        subjects = []
        seen = set()
        for raw_subject in text.split(","):
            subject = raw_subject.strip()
            folded = subject.casefold()
            if subject and folded not in seen:
                seen.add(folded)
                subjects.append(subject)
        if not subjects or len(subjects) > 30:
            return self._result(conversation, conversation.current_state, "Enter 1 to 30 comma-separated subject names.")
        try:
            candidate = self._candidate(phone, subjects=subjects)
        except ValidationError:
            return self._result(conversation, conversation.current_state, "Enter 1 to 30 valid comma-separated subject names.")
        data = conversation.temporary_registration_data.model_copy(update={"subjects": candidate.subjects})
        return await self._advance(
            conversation, message_id, ConversationState.AWAITING_STUDY_PREFERENCES, data,
            "What time should study start? Use HH:MM in 24-hour time, or DEFAULT (08:00).",
            message_timestamp=message_timestamp,
        )

    async def _collect_preferences(self, conversation, message_id, text, phone, message_timestamp):
        data = conversation.temporary_registration_data.model_copy(deep=True)
        step = data.study_preferences_step
        value = text.strip()
        defaults = {
            "study_start": "08:00",
            "study_end": "20:00",
            "language": "en",
            "timezone": "Asia/Kolkata",
        }
        field = {"study_start": "study_start", "study_end": "study_end", "language": "language", "timezone": "timezone"}[step]
        used_default = value.upper() == "DEFAULT"
        if used_default:
            value = defaults[field]

        if step in {"study_start", "study_end"}:
            if not self._valid_time(value):
                expected = "08:00" if step == "study_start" else "20:00"
                return self._result(conversation, conversation.current_state, f"Use a valid 24-hour HH:MM time, or DEFAULT ({expected}).")
            tentative = {**data.study_preferences, field: value}
            if step == "study_end" and not self._valid_interval(
                tentative.get("study_start", defaults["study_start"]), value
            ):
                return self._result(conversation, conversation.current_state, "Study end must be later than study start. Enter another end time or DEFAULT (20:00).")
            data.study_preferences = tentative
            if step == "study_start":
                data.study_preferences_step = "study_end"
                next_prompt = "What time should study end? Use HH:MM in 24-hour time, or DEFAULT (20:00)."
            else:
                data.study_preferences_step = "language"
                next_prompt = "What language do you prefer? Enter a language code such as en, or DEFAULT (en)."
        elif step == "language":
            if not value or len(value) > 20:
                return self._result(conversation, conversation.current_state, "Enter a nonblank preferred language (up to 20 characters), or DEFAULT (en).")
            data.study_preferences = {**data.study_preferences, "language": value}
            data.study_preferences_step = "timezone"
            next_prompt = "What is your IANA timezone, such as Asia/Kolkata, or DEFAULT (Asia/Kolkata)?"
        else:
            try:
                self._candidate(
                    phone,
                    timezone_name=value,
                    preferences=self._preferences(data.study_preferences, timezone_name=value),
                )
            except ValidationError:
                return self._result(conversation, conversation.current_state, "Enter a valid IANA timezone such as Asia/Kolkata, or DEFAULT (Asia/Kolkata).")
            data.study_preferences = {**data.study_preferences, "timezone": value}
            data.study_preferences_step = "timezone"
            if used_default:
                data.defaults_used = [*data.defaults_used, "timezone=Asia/Kolkata"]
            return await self._advance(
                conversation,
                message_id,
                ConversationState.AWAITING_CONFIRMATION,
                data,
                self._confirmation_summary(data),
                message_timestamp=message_timestamp,
            )

        if used_default:
            data.defaults_used = [*data.defaults_used, f"{field}={value}"]
        return await self._advance(
            conversation,
            message_id,
            ConversationState.AWAITING_STUDY_PREFERENCES,
            data,
            next_prompt,
            message_timestamp=message_timestamp,
        )

    async def _advance(self, conversation, message_id, next_state, data, reply, *, message_timestamp=None):
        try:
            updated = await self.conversations.advance(
                conversation,
                message_id=message_id,
                next_state=next_state,
                temporary_registration_data=data,
                reply_text=reply,
                message_timestamp=message_timestamp,
            )
        except DuplicateConversationMessage:
            return await self._duplicate_result(conversation, message_id)
        except ConversationExpired:
            return self._result(conversation, conversation.current_state, "This registration expired. Send REGISTER to start a new one.")
        except (ConcurrentConversationUpdate, ConversationError):
            return self._result(conversation, conversation.current_state, "That update arrived while the conversation changed. Please send your answer again.")
        return self._result(updated, conversation.current_state, reply)

    async def _finalize(self, conversation, message, identification):
        if conversation.current_state != ConversationState.AWAITING_CONFIRMATION:
            return self._result(conversation, conversation.current_state, "Complete the requested details before sending CONFIRM.")
        if not message.sender_phone_number or not self._valid_sender_phone(message.sender_phone_number):
            return self._result(conversation, conversation.current_state, "A valid phone number from this message is required. I can't use a business-scoped ID as a phone number.")
        try:
            profile = self._build_profile(conversation, message.sender_phone_number)
        except ValidationError:
            return self._result(conversation, conversation.current_state, "Some saved details are invalid. Send RESTART to enter them again.")

        expected_operation_id = f"whatsapp-registration:{conversation.conversation_id}"
        operation_id = conversation.finalization_operation_id or expected_operation_id
        if operation_id != expected_operation_id or not self._same_bound_phone(conversation, message):
            return self._result(conversation, conversation.current_state, IDENTITY_BLOCKED_TEXT)
        finalization_message_id = conversation.finalization_message_id or message.whatsapp_message_id
        try:
            if conversation.finalization_status == "in_progress":
                claimed = conversation
            else:
                claimed = await self.conversations.claim_registration_finalization(
                    conversation,
                    message_id=message.whatsapp_message_id,
                    operation_id=operation_id,
                    message_timestamp=message.original_message_timestamp,
                )
        except DuplicateConversationMessage:
            return await self._duplicate_result(conversation, message.whatsapp_message_id)
        except ConversationError:
            return self._result(conversation, conversation.current_state, "Registration changed before confirmation. Please review the current state and try again.")

        try:
            created_profile, _created_now = await self.students.create_for_registration(
                profile.model_dump(mode="json"),
                operation_id,
            )
        except DuplicatePhone:
            return self._result(
                claimed,
                ConversationState.AWAITING_CONFIRMATION,
                "We couldn't create this profile. Please verify account ownership through the approved support process before trying again.",
            )
        except Exception:
            # Keep the operation marker and temporary data; a replay can recover by operation ID.
            return self._result(
                claimed,
                ConversationState.AWAITING_CONFIRMATION,
                "Registration is being safely recovered. Send CONFIRM again shortly; no reply has been sent automatically.",
            )

        try:
            completed = await self.conversations.finish_registration_finalization(
                claimed,
                message_id=finalization_message_id,
                operation_id=operation_id,
                reply_text="Your profile has been created. Registration is complete.",
            )
        except ConversationError:
            return self._result(
                claimed,
                ConversationState.AWAITING_CONFIRMATION,
                "The profile was safely recorded and conversation completion is pending recovery. Send CONFIRM again shortly.",
                student_id=created_profile.get("id"),
            )
        return self._result(
            completed,
            ConversationState.AWAITING_CONFIRMATION,
            "Your profile has been created. Registration is complete.",
            registration_completed=True,
            student_id=created_profile.get("id"),
        )

    async def _recover_finalization(self, conversation, message, identification):
        """Recover only an operation already bound to this conversation and sender."""
        operation_id = f"whatsapp-registration:{conversation.conversation_id}"
        if (
            conversation.finalization_operation_id != operation_id
            or not conversation.finalization_message_id
            or not self._same_bound_phone(conversation, message)
        ):
            return self._result(conversation, conversation.current_state, IDENTITY_BLOCKED_TEXT)

        try:
            profile = await self.students.get_by_registration_operation_id(operation_id)
        except Exception:
            return self._result(
                conversation,
                conversation.current_state,
                "Registration confirmation is pending safe recovery. Please try CONFIRM again shortly.",
            )

        if profile is not None:
            if (
                profile.get("registration_operation_id") != operation_id
                or normalize_phone(profile.get("phone_number", "")) != conversation.sender_phone_number
                or (
                    identification.status == "existing_student_profile_match"
                    and identification.matched_student_id != profile.get("id")
                )
            ):
                return self._result(conversation, conversation.current_state, IDENTITY_BLOCKED_TEXT)
            return await self._complete_recovered_profile(conversation, profile)

        # If fresh identification found another profile, it is not evidence for this
        # operation. Keep the marker intact so an operator or later retry can resolve it.
        if identification.status == "existing_student_profile_match":
            return self._result(conversation, conversation.current_state, IDENTITY_BLOCKED_TEXT)
        return await self._finalize(conversation, message, identification)

    async def _complete_recovered_profile(self, conversation, profile):
        try:
            completed = await self.conversations.finish_registration_finalization(
                conversation,
                message_id=conversation.finalization_message_id,
                operation_id=conversation.finalization_operation_id,
                reply_text="Your profile has been created. Registration is complete.",
            )
        except ConversationError:
            return self._result(
                conversation,
                ConversationState.AWAITING_CONFIRMATION,
                "Registration is safely recorded and conversation completion is pending recovery. Please try CONFIRM again.",
            )
        return self._result(
            completed,
            ConversationState.AWAITING_CONFIRMATION,
            "Your profile has been created. Registration is complete.",
            registration_completed=True,
            student_id=profile.get("id"),
        )

    async def _completed_confirmation_replay(self, conversation, message, identification):
        operation_id = f"whatsapp-registration:{conversation.conversation_id}"
        if (
            conversation.finalization_operation_id != operation_id
            or not self._same_bound_phone(conversation, message)
        ):
            return self._result(conversation, conversation.current_state, IDENTITY_BLOCKED_TEXT)
        try:
            profile = await self.students.get_by_registration_operation_id(operation_id)
        except Exception:
            profile = None
        if (
            profile is None
            or profile.get("registration_operation_id") != operation_id
            or normalize_phone(profile.get("phone_number", "")) != conversation.sender_phone_number
            or (
                identification.status == "existing_student_profile_match"
                and identification.matched_student_id != profile.get("id")
            )
        ):
            return self._result(conversation, conversation.current_state, IDENTITY_BLOCKED_TEXT)
        return self._result(
            conversation,
            ConversationState.COMPLETED,
            "Your profile has been created. Registration is complete.",
            registration_completed=True,
            student_id=profile.get("id"),
        )

    async def _duplicate_result(self, conversation, message_id):
        stored = self.conversations.processed_result_for_message(conversation, message_id)
        if stored is not None:
            return StudentRegistrationResult(
                conversation_id=conversation.conversation_id,
                previous_state=stored.previous_state,
                current_state=stored.current_state,
                reply_text=stored.reply_text,
                registration_completed=stored.registration_completed,
            )
        if conversation.current_state == ConversationState.COMPLETED:
            student_id = None
            if conversation.finalization_operation_id:
                try:
                    existing = await self.students.repository.get_student_by_registration_operation_id(
                        conversation.finalization_operation_id
                    )
                    student_id = str(existing["_id"]) if existing and existing.get("_id") else None
                except Exception:
                    pass
            return self._result(
                conversation,
                conversation.current_state,
                "That registration message was already handled.",
                registration_completed=True,
                student_id=student_id,
            )
        return self._result(conversation, conversation.current_state, "That message was already handled and did not advance registration again.")

    @staticmethod
    def _build_profile(conversation, phone_number):
        data = conversation.temporary_registration_data
        prefs = StudentRegistrationService._preferences(data.study_preferences)
        return StudentCreate(
            name=data.name,
            phone_number=normalize_phone(phone_number),
            department=data.department,
            semester=data.semester,
            subjects=data.subjects,
            timezone=data.study_preferences.get("timezone", "Asia/Kolkata"),
            preferences=prefs,
        )

    @staticmethod
    def _preferences(values, timezone_name=None):
        return StudentPreferences(
            study_start=time.fromisoformat(values.get("study_start", "08:00")),
            study_end=time.fromisoformat(values.get("study_end", "20:00")),
            language=values.get("language", "en"),
        )

    @staticmethod
    def _candidate(phone, *, name=None, department=None, semester=None, subjects=None, timezone_name="Asia/Kolkata", preferences=None):
        return StudentCreate(
            name=name or "Validation Name",
            phone_number=normalize_phone(phone),
            department=department or "Validation Department",
            semester=semester if semester is not None else 1,
            subjects=subjects if subjects is not None else [],
            timezone=timezone_name,
            preferences=preferences or StudentPreferences(),
        )

    @staticmethod
    def _valid_sender_phone(phone):
        try:
            StudentRegistrationService._candidate(phone)
            return True
        except ValidationError:
            return False

    @staticmethod
    def _valid_time(value):
        return bool(re.fullmatch(r"(?:[01]\d|2[0-3]):[0-5]\d", value))

    @staticmethod
    def _valid_interval(start, end):
        try:
            return time.fromisoformat(start) < time.fromisoformat(end)
        except ValueError:
            return False

    @staticmethod
    def _confirmation_summary(data):
        values = data.study_preferences
        defaults = ", ".join(data.defaults_used) if data.defaults_used else "none"
        subjects = ", ".join(data.subjects)
        return (
            "Please review your profile details:\n"
            f"Name: {data.name}\nDepartment: {data.department}\nSemester: {data.semester}\n"
            f"Subjects: {subjects}\nStudy time: {values.get('study_start', '08:00')}–{values.get('study_end', '20:00')}\n"
            f"Language: {values.get('language', 'en')}\nTimezone: {values.get('timezone', 'Asia/Kolkata')}\n"
            f"Defaults used: {defaults}.\n"
            "No profile has been created yet. Reply CONFIRM to create it, RESTART to clear these details, or CANCEL to stop."
        )

    @staticmethod
    def _prompt_for_state(conversation):
        prompts = {
            ConversationState.NEW: "Send REGISTER when you're ready to begin.",
            ConversationState.AWAITING_NAME: "Please enter your name.",
            ConversationState.AWAITING_DEPARTMENT: "Please enter your department.",
            ConversationState.AWAITING_SEMESTER: "Enter a whole semester number from 1 to 12.",
            ConversationState.AWAITING_SUBJECTS: "Enter your subjects separated by commas.",
            ConversationState.AWAITING_STUDY_PREFERENCES: "Please enter the requested study preference, or DEFAULT where offered.",
            ConversationState.AWAITING_CONFIRMATION: "Reply CONFIRM, RESTART, or CANCEL.",
            ConversationState.COMPLETED: "Registration is complete.",
            ConversationState.CANCELLED: "Registration was cancelled.",
            ConversationState.EXPIRED: "Registration expired. Send REGISTER to begin again.",
        }
        return prompts.get(conversation.current_state, HELP_TEXT)

    @staticmethod
    def _same_identity(conversation, identity):
        return (
            conversation.business_account_id == identity.business_account_id
            and conversation.receiving_phone_number_id == identity.receiving_phone_number_id
            and conversation.identity_kind == identity.identity_kind
            and conversation.identity_key == identity.identity_key
        )

    @staticmethod
    def _same_bound_phone(conversation, message):
        try:
            return bool(conversation.sender_phone_number) and normalize_phone(
                message.sender_phone_number or ""
            ) == conversation.sender_phone_number
        except ValueError:
            return False

    @staticmethod
    def _is_duplicate(conversation, message_id):
        return message_id in conversation.processed_message_ids or message_id == conversation.last_processed_message_id

    @staticmethod
    def _result(
        conversation,
        previous_state,
        reply,
        *,
        registration_completed=False,
        student_id=None,
    ):
        current_state = conversation.current_state if conversation else ConversationState.NEW
        return StudentRegistrationResult(
            conversation_id=conversation.conversation_id if conversation else None,
            previous_state=previous_state,
            current_state=current_state,
            reply_text=reply,
            registration_completed=registration_completed,
            student_id=student_id,
        )
