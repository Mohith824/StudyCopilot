"""Claim and process persisted incoming WhatsApp messages."""

from uuid import uuid4

from app.config import Settings, settings
from app.database.whatsapp_incoming_message_repository import WhatsAppIncomingMessageRepository
from app.schemas.whatsapp import StoredWhatsAppIncomingMessage
from app.services.student_identification_service import (
    StudentIdentificationResult,
    StudentIdentificationService,
)


class MessageProcessingError(Exception):
    """Safe processor failure carrying only a sanitized error code."""

    def __init__(self, code: str):
        self.code = code
        super().__init__(code)


class PlaceholderMessageProcessor:
    """Validate supported message data without external or student side effects."""

    async def process(self, message: StoredWhatsAppIncomingMessage) -> None:
        if message.message_type != "text":
            raise MessageProcessingError("unsupported_message_type")
        if not message.text_content or not message.text_content.strip():
            raise MessageProcessingError("empty_text_message")


class WhatsAppMessageProcessingService:
    def __init__(
        self,
        repository: WhatsAppIncomingMessageRepository,
        processor: PlaceholderMessageProcessor | None = None,
        student_identification_service: StudentIdentificationService | None = None,
        config: Settings = settings,
        worker_id: str | None = None,
    ):
        self.repository = repository
        self.processor = processor or PlaceholderMessageProcessor()
        self.student_identification_service = student_identification_service
        self.config = config
        self.worker_id = worker_id or f"worker-{uuid4().hex}"

    async def process_one(self) -> bool:
        """Recover leases, process at most one due event, and report whether claimed."""
        await self.repository.recover_expired_leases(
            max_attempts=self.config.whatsapp_worker_max_attempts
        )
        sequential_claim = hasattr(self.processor, "route_message") and hasattr(
            self.repository, "claim_next_sequential"
        )
        claim = (
            await self.repository.claim_next_sequential(
                self.worker_id,
                lease_seconds=self.config.whatsapp_worker_lease_seconds,
                max_attempts=self.config.whatsapp_worker_max_attempts,
            )
            if sequential_claim
            else await self.repository.claim_next(
                self.worker_id,
                lease_seconds=self.config.whatsapp_worker_lease_seconds,
                max_attempts=self.config.whatsapp_worker_max_attempts,
            )
        )
        if claim is None:
            return False
        if sequential_claim:
            claimed = claim["claimed_message"]
        else:
            claimed = claim

        try:
            return await self._process_claimed(claimed)
        finally:
            if sequential_claim:
                await self.repository.release_scope(claim["scope_key"], claim["scope_lock_token"])

    async def _process_claimed(self, claimed: dict) -> bool:
        message = StoredWhatsAppIncomingMessage.model_validate(claimed)
        identity = (message.receiving_phone_number_id, message.whatsapp_message_id, message.claim_token)
        try:
            if hasattr(self.processor, "route_message"):
                routed = await self.processor.route_message(message)
                identification = routed.identification
                routing = routed.routing_result
            else:
                identification = (
                    await self.student_identification_service.identify(message)
                    if self.student_identification_service is not None
                    else self._identity_without_repository(message)
                )
                await self.processor.process(message)
                routing = None
        except MessageProcessingError as exc:
            await self.repository.record_failure(
                identity[0], identity[1], identity[2] or "", exc.code,
                max_attempts=self.config.whatsapp_worker_max_attempts,
                base_retry_seconds=self.config.whatsapp_worker_retry_base_seconds,
                max_retry_seconds=self.config.whatsapp_worker_retry_max_seconds,
            )
            return True
        except Exception:
            await self.repository.record_failure(
                identity[0], identity[1], identity[2] or "", "processor_error",
                max_attempts=self.config.whatsapp_worker_max_attempts,
                base_retry_seconds=self.config.whatsapp_worker_retry_base_seconds,
                max_retry_seconds=self.config.whatsapp_worker_retry_max_seconds,
            )
            return True

        completed = await self.repository.mark_completed(
            identity[0],
            identity[1],
            identity[2] or "",
            identification_status=identification.status,
            matched_student_id=identification.matched_student_id,
            identity_linkage_status=identification.linkage_status,
            routing_status=routing.outcome if routing is not None else "no_reply",
            routing_outgoing_message_id=routing.outgoing_message_id if routing is not None else None,
            routing_sanitized_reason=routing.sanitized_reason if routing is not None else None,
        )
        if not completed:
            raise RuntimeError("incoming claim expired before routing result was persisted")
        return True

    @staticmethod
    def _identity_without_repository(message: StoredWhatsAppIncomingMessage) -> StudentIdentificationResult:
        if message.identity_conflict:
            return StudentIdentificationResult(status="identity_conflict_or_ambiguity")
        if not message.sender_phone_number and not message.business_scoped_user_id:
            return StudentIdentificationResult(status="missing_sender_identity")
        return StudentIdentificationResult(status="unknown_student")
