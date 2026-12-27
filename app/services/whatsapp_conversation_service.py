"""Conversation identity resolution and optimistic state transition service."""

from datetime import datetime, timedelta, timezone

from app.database.whatsapp_conversation_repository import WhatsAppConversationRepository
from app.schemas.whatsapp import StoredWhatsAppIncomingMessage
from app.schemas.whatsapp_conversation import (
    ConversationIdentity,
    ConversationState,
    TemporaryRegistrationData,
    WhatsAppConversation,
)
from app.services.phone_normalization import normalize_phone
from app.services.student_identification_service import StudentIdentificationResult


class ConversationError(Exception):
    """Base class for safe conversation-management errors."""


class MissingConversationIdentity(ConversationError):
    pass


class ConflictingConversationIdentity(ConversationError):
    pass


class InvalidConversationTransition(ConversationError):
    pass


class DuplicateConversationMessage(ConversationError):
    pass


class ConcurrentConversationUpdate(ConversationError):
    pass


class ConversationExpired(ConversationError):
    pass


class StaleConversationMessage(ConversationError):
    pass


class ConversationStateService:
    """Persist conversation state without starting registration or sending replies."""

    TRANSITIONS = {
        ConversationState.NEW: {ConversationState.AWAITING_NAME, ConversationState.CANCELLED},
        ConversationState.AWAITING_NAME: {ConversationState.AWAITING_DEPARTMENT, ConversationState.CANCELLED},
        ConversationState.AWAITING_DEPARTMENT: {ConversationState.AWAITING_SEMESTER, ConversationState.CANCELLED},
        ConversationState.AWAITING_SEMESTER: {ConversationState.AWAITING_SUBJECTS, ConversationState.CANCELLED},
        ConversationState.AWAITING_SUBJECTS: {
            ConversationState.AWAITING_STUDY_PREFERENCES,
            ConversationState.CANCELLED,
        },
        ConversationState.AWAITING_STUDY_PREFERENCES: {
            ConversationState.AWAITING_STUDY_PREFERENCES,
            ConversationState.AWAITING_CONFIRMATION,
            ConversationState.CANCELLED,
        },
        ConversationState.AWAITING_CONFIRMATION: {ConversationState.COMPLETED, ConversationState.CANCELLED},
    }

    def __init__(self, repository: WhatsAppConversationRepository, expiration_seconds: int = 86_400):
        if expiration_seconds < 1:
            raise ValueError("expiration_seconds must be positive")
        self.repository = repository
        self.expiration_seconds = expiration_seconds

    @staticmethod
    def identity_for_message(
        message: StoredWhatsAppIncomingMessage,
        identification: StudentIdentificationResult | None = None,
    ) -> ConversationIdentity:
        if message.identity_conflict:
            raise ConflictingConversationIdentity("sender identity is ambiguous")
        if not message.business_account_id or not message.receiving_phone_number_id:
            raise MissingConversationIdentity("conversation account scope is missing")

        sender_phone = normalize_phone(message.sender_phone_number) if message.sender_phone_number else None
        scoped_user_id = message.business_scoped_user_id
        if scoped_user_id:
            identity_kind = "business_scoped_user_id"
            identity_key = scoped_user_id
        elif sender_phone:
            identity_kind = "phone_number"
            identity_key = sender_phone
        else:
            raise MissingConversationIdentity("sender has no usable identity")

        verified_student_id = None
        linkage_status = "unverified"
        if (
            identification is not None
            and identification.status == "existing_student_profile_match"
            and identification.linkage_status == "verified"
            and identification.matched_student_id
        ):
            verified_student_id = identification.matched_student_id
            linkage_status = "verified"

        return ConversationIdentity(
            business_account_id=message.business_account_id,
            receiving_phone_number_id=message.receiving_phone_number_id,
            sender_phone_number=sender_phone,
            business_scoped_user_id=scoped_user_id,
            identity_kind=identity_kind,
            identity_key=identity_key,
            linked_student_id=verified_student_id,
            identity_linkage_status=linkage_status,
        )

    async def get_or_create_for_message(
        self,
        message: StoredWhatsAppIncomingMessage,
        *,
        initial_message_id: str | None = None,
        identification: StudentIdentificationResult | None = None,
        now: datetime | None = None,
    ) -> tuple[WhatsAppConversation, bool]:
        now = now or datetime.now(timezone.utc)
        identity = self.identity_for_message(message, identification)
        if initial_message_id:
            prior = await self.repository.find_by_identity_and_message(identity, initial_message_id)
            if prior is not None:
                return prior, False
        existing = await self.repository.get_active(identity, now=now)
        if existing is not None:
            return await self._reconcile_linkage(existing, identity, now), False

        seen_ids = [initial_message_id] if initial_message_id else []
        conversation = WhatsAppConversation(
            business_account_id=identity.business_account_id,
            receiving_phone_number_id=identity.receiving_phone_number_id,
            sender_phone_number=identity.sender_phone_number,
            business_scoped_user_id=identity.business_scoped_user_id,
            identity_kind=identity.identity_kind,
            identity_key=identity.identity_key,
            linked_student_id=identity.linked_student_id,
            identity_linkage_status=identity.identity_linkage_status,
            created_at=now,
            updated_at=now,
            expires_at=now + timedelta(seconds=self.expiration_seconds),
            last_processed_message_id=initial_message_id,
            processed_message_ids=seen_ids,
        )
        return await self.repository.create_or_get_active(conversation, now=now)

    async def find_for_message(
        self,
        message: StoredWhatsAppIncomingMessage,
        *,
        message_id: str,
        identification: StudentIdentificationResult | None = None,
        now: datetime | None = None,
    ) -> WhatsAppConversation | None:
        identity = self.identity_for_message(message, identification)
        prior = await self.repository.find_by_identity_and_message(identity, message_id)
        if prior is not None:
            if prior.is_active:
                return await self._reconcile_linkage(prior, identity, now or datetime.now(timezone.utc))
            return prior
        existing = await self.repository.get_active(identity, now=now)
        if existing is not None:
            return await self._reconcile_linkage(existing, identity, now or datetime.now(timezone.utc))
        return None

    @staticmethod
    def processed_result_for_message(
        conversation: WhatsAppConversation | None,
        message_id: str,
    ):
        if conversation is None:
            return None
        for result in conversation.processed_message_results:
            if result.message_id == message_id:
                return result
        return None

    async def _reconcile_linkage(
        self,
        existing: WhatsAppConversation,
        identity: ConversationIdentity,
        now: datetime,
    ) -> WhatsAppConversation:
        if existing.linked_student_id == identity.linked_student_id:
            if existing.linked_student_id and identity.identity_linkage_status != "verified":
                raise ConflictingConversationIdentity("the current identity verification is no longer valid")
            return existing
        if (
            existing.linked_student_id is None
            and identity.linked_student_id is not None
            and identity.identity_linkage_status == "verified"
        ):
            upgraded = await self.repository.attach_verified_student(
                existing,
                student_id=identity.linked_student_id,
                now=now,
            )
            if upgraded is not None:
                return upgraded
            refreshed = await self.repository.get_by_id(existing.conversation_id)
            if (
                refreshed is not None
                and refreshed.identity_linkage_status == "verified"
                and refreshed.linked_student_id == identity.linked_student_id
            ):
                return refreshed
        raise ConflictingConversationIdentity("verified student linkage changed during an active conversation")

    async def claim_registration_finalization(
        self,
        conversation: WhatsAppConversation,
        *,
        message_id: str,
        operation_id: str,
        message_timestamp: datetime | None = None,
        now: datetime | None = None,
    ) -> WhatsAppConversation:
        now = now or datetime.now(timezone.utc)
        if conversation.finalization_status == "in_progress":
            if conversation.finalization_message_id == message_id:
                return conversation
            raise ConcurrentConversationUpdate("another confirmation is already being finalized")
        if conversation.current_state != ConversationState.AWAITING_CONFIRMATION:
            raise InvalidConversationTransition("registration is not awaiting confirmation")
        if (
            message_timestamp is not None
            and conversation.last_processed_message_timestamp is not None
            and message_timestamp < conversation.last_processed_message_timestamp
        ):
            raise StaleConversationMessage("confirmation is older than the last applied message")
        if message_id in conversation.processed_message_ids:
            raise DuplicateConversationMessage("message was already applied to this conversation")
        claimed = await self.repository.claim_registration_finalization(
            conversation.conversation_id,
            expected_version=conversation.state_version,
            message_id=message_id,
            operation_id=operation_id,
            expiration_seconds=self.expiration_seconds,
            message_timestamp=message_timestamp,
            now=now,
        )
        if claimed is not None:
            return claimed
        current = await self.repository.get_by_id(conversation.conversation_id)
        if current is not None and current.finalization_status == "in_progress":
            if current.finalization_message_id == message_id:
                return current
            raise ConcurrentConversationUpdate("another confirmation is already being finalized")
        if current is not None and message_id in current.processed_message_ids:
            raise DuplicateConversationMessage("message was already applied to this conversation")
        if current is None or not current.is_active or current.expires_at <= now:
            raise ConversationExpired("conversation is no longer active")
        raise ConcurrentConversationUpdate("conversation changed while confirming registration")

    async def finish_registration_finalization(
        self,
        conversation: WhatsAppConversation,
        *,
        message_id: str,
        operation_id: str,
        reply_text: str = "Your profile has been created. Registration is complete.",
        now: datetime | None = None,
    ) -> WhatsAppConversation:
        finished = await self.repository.finish_registration(
            conversation.conversation_id,
            expected_version=conversation.state_version,
            message_id=message_id,
            operation_id=operation_id,
            reply_text=reply_text,
            message_timestamp=conversation.last_processed_message_timestamp,
            now=now,
        )
        if finished is not None:
            return finished
        current = await self.repository.get_by_id(conversation.conversation_id)
        if current is not None and current.current_state == ConversationState.COMPLETED:
            return current
        raise ConcurrentConversationUpdate("registration finalization could not be completed")

    async def abort_registration_finalization(
        self,
        conversation: WhatsAppConversation,
        *,
        operation_id: str,
        now: datetime | None = None,
    ) -> bool:
        return await self.repository.abort_registration_finalization(
            conversation.conversation_id,
            expected_version=conversation.state_version,
            operation_id=operation_id,
            now=now,
        )

    async def advance(
        self,
        conversation: WhatsAppConversation,
        *,
        message_id: str,
        next_state: ConversationState,
        temporary_registration_data: TemporaryRegistrationData | None = None,
        reply_text: str | None = None,
        message_timestamp: datetime | None = None,
        now: datetime | None = None,
    ) -> WhatsAppConversation:
        now = now or datetime.now(timezone.utc)
        try:
            next_state = ConversationState(next_state)
        except ValueError as exc:
            raise InvalidConversationTransition("requested conversation state is not recognized") from exc
        if message_id in conversation.processed_message_ids or message_id == conversation.last_processed_message_id:
            raise DuplicateConversationMessage("message was already applied to this conversation")
        if conversation.expires_at <= now or not conversation.is_active:
            raise ConversationExpired("conversation is no longer active")
        if (
            message_timestamp is not None
            and conversation.last_processed_message_timestamp is not None
            and message_timestamp < conversation.last_processed_message_timestamp
        ):
            raise StaleConversationMessage("message timestamp is older than the last applied conversation message")
        if next_state not in self.TRANSITIONS.get(conversation.current_state, set()):
            raise InvalidConversationTransition("requested conversation state transition is not allowed")

        if next_state in {ConversationState.COMPLETED, ConversationState.CANCELLED}:
            temporary_registration_data = TemporaryRegistrationData()
        updated = await self.repository.update_state(
            conversation.conversation_id,
            expected_version=conversation.state_version,
            message_id=message_id,
            next_state=next_state,
            expiration_seconds=self.expiration_seconds,
            temporary_registration_data=temporary_registration_data,
            previous_state=conversation.current_state,
            reply_text=reply_text,
            message_timestamp=message_timestamp,
            now=now,
        )
        if updated is not None:
            return updated
        current = await self.repository.get_by_id(conversation.conversation_id)
        if current is not None and (
            message_id in current.processed_message_ids or message_id == current.last_processed_message_id
        ):
            raise DuplicateConversationMessage("message was already applied to this conversation")
        if current is None or not current.is_active or current.expires_at <= now:
            raise ConversationExpired("conversation is no longer active")
        raise ConcurrentConversationUpdate("conversation changed while processing this message")

    async def cancel(
        self,
        conversation: WhatsAppConversation,
        *,
        message_id: str,
        reply_text: str | None = None,
        message_timestamp: datetime | None = None,
        now: datetime | None = None,
    ) -> WhatsAppConversation:
        return await self.advance(
            conversation,
            message_id=message_id,
            next_state=ConversationState.CANCELLED,
            temporary_registration_data=TemporaryRegistrationData(),
            reply_text=reply_text,
            message_timestamp=message_timestamp,
            now=now,
        )

    async def reset(
        self,
        conversation: WhatsAppConversation,
        *,
        message_id: str,
        reply_text: str | None = None,
        message_timestamp: datetime | None = None,
        now: datetime | None = None,
    ) -> WhatsAppConversation:
        now = now or datetime.now(timezone.utc)
        if message_id in conversation.processed_message_ids or message_id == conversation.last_processed_message_id:
            raise DuplicateConversationMessage("message was already applied to this conversation")
        if conversation.expires_at <= now or not conversation.is_active:
            raise ConversationExpired("conversation is no longer active")
        updated = await self.repository.reset(
            conversation.conversation_id,
            expected_version=conversation.state_version,
            message_id=message_id,
            expiration_seconds=self.expiration_seconds,
            previous_state=conversation.current_state,
            reply_text=reply_text,
            message_timestamp=message_timestamp,
            now=now,
        )
        if updated is not None:
            return updated
        current = await self.repository.get_by_id(conversation.conversation_id)
        if current is not None and message_id in current.processed_message_ids:
            raise DuplicateConversationMessage("message was already applied to this conversation")
        if current is None or not current.is_active or current.expires_at <= now:
            raise ConversationExpired("conversation is no longer active")
        raise ConcurrentConversationUpdate("conversation changed while processing this message")
