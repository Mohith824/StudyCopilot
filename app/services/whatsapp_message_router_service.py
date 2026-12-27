"""Internal routing from durable incoming WhatsApp events to safe reply work."""

import re
from dataclasses import dataclass

from pydantic import BaseModel

from app.config import Settings, settings
from app.database.whatsapp_outgoing_message_repository import (
    WhatsAppOutgoingMessageRepository,
    WhatsAppRecipientPreferenceRepository,
)
from app.schemas.whatsapp import StoredWhatsAppIncomingMessage
from app.schemas.whatsapp_outgoing_message import WhatsAppOutgoingMessage, WhatsAppRoutingResult
from app.services.phone_normalization import normalize_phone
from app.services.student_identification_service import (
    StudentIdentificationResult,
    StudentIdentificationService,
)
from app.services.student_registration_service import StudentRegistrationService
from app.services.whatsapp_conversation_service import (
    ConversationError,
    ConversationStateService,
)


@dataclass(frozen=True)
class RoutedIncomingMessage:
    identification: StudentIdentificationResult
    routing_result: WhatsAppRoutingResult


class WhatsAppMessageRouterService:
    def __init__(
        self,
        identification: StudentIdentificationService,
        registration: StudentRegistrationService,
        conversations: ConversationStateService,
        outgoing: WhatsAppOutgoingMessageRepository,
        preferences: WhatsAppRecipientPreferenceRepository,
        *,
        config: Settings = settings,
    ):
        self.identification = identification
        self.registration = registration
        self.conversations = conversations
        self.outgoing = outgoing
        self.preferences = preferences
        self.config = config

    async def route_message(self, message: StoredWhatsAppIncomingMessage) -> RoutedIncomingMessage:
        identification = await self.identification.identify(message)
        no_reply = lambda reason, conversation_id=None: RoutedIncomingMessage(
            identification,
            WhatsAppRoutingResult(
                source_incoming_message_id=message.whatsapp_message_id,
                receiving_phone_number_id=message.receiving_phone_number_id,
                outcome="no_reply",
                conversation_id=conversation_id,
                sanitized_reason=reason,
            ),
        )

        destination = self._destination(message)
        if (
            not message.business_account_id
            or not message.receiving_phone_number_id
            or message.business_account_id != self.config.whatsapp_business_account_id
            or message.receiving_phone_number_id != self.config.whatsapp_phone_number_id
        ):
            return no_reply("account_scope_unavailable")
        if message.identity_conflict or identification.status in {
            "missing_sender_identity", "identity_conflict_or_ambiguity"
        }:
            return no_reply("ambiguous_or_missing_identity")
        if not destination:
            return no_reply("recipient_phone_unavailable")

        text = (message.text_content or "").strip()
        command = text.upper()
        scope = (message.business_account_id, message.receiving_phone_number_id, destination)
        if command in {"STOP", "UNSUBSCRIBE", "CANCEL SUBSCRIPTIONS"}:
            await self.preferences.set_opt_out(*scope, True)
            return no_reply("recipient_opted_out")
        if command in {"START", "UNSTOP", "SUBSCRIBE"}:
            await self.preferences.set_opt_out(*scope, False)
            if not self.config.whatsapp_automatic_replies_enabled:
                return no_reply("automatic_replies_disabled")
            return await self._queue_reply(message, identification, destination, "StudyPilot messages are enabled again. Send HELP for information.")

        if await self.preferences.is_opted_out(*scope):
            return no_reply("recipient_opted_out")
        if message.message_type != "text":
            return no_reply("unsupported_message_type")
        if not self.config.whatsapp_automatic_replies_enabled:
            return no_reply("automatic_replies_disabled")

        try:
            conversation = await self.conversations.find_for_message(
                message,
                message_id=message.whatsapp_message_id,
                identification=identification,
            )
        except ConversationError:
            return no_reply("conversation_identity_conflict")
        if (
            conversation is not None
            and message.original_message_timestamp is not None
            and conversation.last_processed_message_timestamp is not None
            and message.original_message_timestamp < conversation.last_processed_message_timestamp
            and message.whatsapp_message_id not in conversation.processed_message_ids
        ):
            return no_reply("out_of_order_message")

        # A retry can arrive after registration side effects committed but before
        # the outbox row was written. The conversation result is the durable
        # source of the exact reply for this message, even after fresh identity
        # lookup now sees the newly-created profile as unverified.
        stored_result = self.conversations.processed_result_for_message(
            conversation, message.whatsapp_message_id
        )
        if stored_result is not None:
            return await self._queue_reply(
                message,
                identification,
                destination,
                stored_result.reply_text,
                conversation,
                conversation_id=conversation.conversation_id,
            )

        if identification.status == "existing_student_profile_match":
            if identification.linkage_status != "verified":
                text_reply = (
                    "I can't access an existing account until its ownership is verified. "
                    "Please contact support through the approved channel."
                )
                if self.config.whatsapp_support_contact:
                    text_reply += f" Support: {self.config.whatsapp_support_contact}."
            else:
                if command == "HELP":
                    text_reply = (
                        "Welcome to StudyPilot. Study management features are coming soon. "
                        "For help with your account, contact the approved support channel."
                    )
                    if self.config.whatsapp_support_contact:
                        text_reply += f" Support: {self.config.whatsapp_support_contact}."
                else:
                    text_reply = "Welcome to StudyPilot. Study management features are coming soon. Send HELP for information."
            return await self._queue_reply(
                message,
                identification,
                destination,
                text_reply,
                conversation,
                requires_verified_identity=identification.linkage_status == "verified",
                expected_student_id=identification.matched_student_id,
            )

        result = await self.registration.process_message(message, identification, conversation)
        return await self._queue_reply(
            message,
            identification,
            destination,
            result.reply_text,
            conversation,
            conversation_id=result.conversation_id,
        )

    async def _queue_reply(
        self,
        message,
        identification,
        destination,
        reply,
        conversation=None,
        *,
        conversation_id=None,
        requires_verified_identity=False,
        expected_student_id=None,
    ):
        identity_kind = "business_scoped_user_id" if message.business_scoped_user_id else "phone_number"
        identity_key = message.business_scoped_user_id or destination
        outgoing_message = WhatsAppOutgoingMessage(
            source_incoming_message_id=message.whatsapp_message_id,
            business_account_id=message.business_account_id or "",
            receiving_phone_number_id=message.receiving_phone_number_id,
            recipient_identity_kind=identity_kind,
            recipient_identity_key=identity_key,
            normalized_destination=destination,
            conversation_id=conversation_id or (conversation.conversation_id if conversation else None),
            requires_verified_identity=requires_verified_identity,
            expected_student_id=expected_student_id,
            reply_content=reply,
            service_window_started_at=message.original_message_timestamp,
            synthetic_source=message.synthetic_source or not message.source_authenticated,
        )
        saved, _created = await self.outgoing.create_pending(outgoing_message)
        return RoutedIncomingMessage(
            identification,
            WhatsAppRoutingResult(
                source_incoming_message_id=message.whatsapp_message_id,
                receiving_phone_number_id=message.receiving_phone_number_id,
                outcome="reply",
                outgoing_message_id=saved.outgoing_message_id,
                conversation_id=saved.conversation_id,
            ),
        )

    @staticmethod
    def _destination(message: StoredWhatsAppIncomingMessage) -> str | None:
        if not message.sender_phone_number:
            return None
        destination = normalize_phone(message.sender_phone_number)
        return destination if re.fullmatch(r"\+[1-9]\d{7,14}", destination) else None
