"""Internal service for independent, operator-approved WhatsApp identity links."""

import re
from datetime import datetime, timedelta, timezone

from bson import ObjectId
from pydantic import ValidationError

from app.database.student_repository import StudentRepository
from app.database.whatsapp_incoming_message_repository import WhatsAppIncomingMessageRepository
from app.database.whatsapp_student_identity_repository import (
    IdentityLinkConflict,
    WhatsAppStudentIdentityRepository,
)
from app.schemas.whatsapp_identity import WhatsAppIdentityReview, WhatsAppStudentIdentityLink
from app.services.phone_normalization import normalize_phone


class IdentityVerificationError(Exception):
    """Safe base error for local operator verification actions."""


class IdentityApprovalRequired(IdentityVerificationError):
    pass


class IdentityVerificationConflict(IdentityVerificationError):
    pass


class StoredMessageNotFound(IdentityVerificationError):
    pass


class WhatsAppIdentityVerificationService:
    def __init__(
        self,
        incoming_messages: WhatsAppIncomingMessageRepository,
        students: StudentRepository,
        identities: WhatsAppStudentIdentityRepository,
        *,
        business_account_id: str,
        receiving_phone_number_id: str,
        phone_revalidation_days: int = 180,
    ):
        if not business_account_id or not receiving_phone_number_id:
            raise ValueError("configured WhatsApp account and receiving phone scope are required")
        if phone_revalidation_days < 1:
            raise ValueError("phone_revalidation_days must be positive")
        self.incoming_messages = incoming_messages
        self.students = students
        self.identities = identities
        self.business_account_id = business_account_id
        self.receiving_phone_number_id = receiving_phone_number_id
        self.phone_revalidation_days = phone_revalidation_days

    async def preview_linkage(
        self,
        *,
        receiving_phone_number_id: str,
        message_id: str,
        student_id: str,
        verification_reference: str,
        now: datetime | None = None,
    ) -> WhatsAppIdentityReview:
        now = now or datetime.now(timezone.utc)
        message, student, kind, key, phone = await self._resolve_request(
            receiving_phone_number_id=receiving_phone_number_id,
            message_id=message_id,
            student_id=student_id,
        )
        revalidate_at = (
            now + timedelta(days=self.phone_revalidation_days) if kind == "phone_number" else None
        )
        try:
            WhatsAppStudentIdentityLink(
                student_id=str(student["_id"]),
                business_account_id=message.business_account_id,
                receiving_phone_number_id=message.receiving_phone_number_id,
                identity_kind=kind,
                identity_key=key,
                business_scoped_user_id=message.business_scoped_user_id if kind == "business_scoped_user_id" else None,
                normalized_sender_phone_number=phone,
                verification_reference=verification_reference,
                verified_at=now,
                created_at=now,
                updated_at=now,
                revalidate_at=revalidate_at,
            )
        except ValidationError as exc:
            raise IdentityVerificationError("verification reference or identity data is invalid") from exc
        return WhatsAppIdentityReview(
            message_id=message.whatsapp_message_id,
            student_id=str(student["_id"]),
            business_account_id=message.business_account_id,
            receiving_phone_number_id=message.receiving_phone_number_id,
            identity_kind=kind,
            normalized_sender_phone_number=phone,
            phone_matches_student_profile=phone is not None and phone == normalize_phone(student["phone_number"]),
            verification_reference=verification_reference,
            revalidate_at=revalidate_at,
        )

    async def approve_linkage(
        self,
        *,
        receiving_phone_number_id: str,
        message_id: str,
        student_id: str,
        verification_reference: str,
        explicit_operator_approval: bool,
        now: datetime | None = None,
    ) -> tuple[WhatsAppStudentIdentityLink, bool]:
        if explicit_operator_approval is not True:
            raise IdentityApprovalRequired("explicit trusted-operator approval is required")
        now = now or datetime.now(timezone.utc)
        message, student, kind, key, phone = await self._resolve_request(
            receiving_phone_number_id=receiving_phone_number_id,
            message_id=message_id,
            student_id=student_id,
        )
        revalidate_at = (
            now + timedelta(days=self.phone_revalidation_days) if kind == "phone_number" else None
        )
        try:
            linkage = WhatsAppStudentIdentityLink(
                student_id=str(student["_id"]),
                business_account_id=message.business_account_id,
                receiving_phone_number_id=message.receiving_phone_number_id,
                identity_kind=kind,
                identity_key=key,
                business_scoped_user_id=message.business_scoped_user_id if kind == "business_scoped_user_id" else None,
                normalized_sender_phone_number=phone,
                verification_status="verified",
                verification_method="manual_operator",
                verification_reference=verification_reference,
                verified_at=now,
                created_at=now,
                updated_at=now,
                revalidate_at=revalidate_at,
            )
            document, created = await self.identities.create_verified_linkage(linkage, now=now)
        except IdentityLinkConflict as exc:
            raise IdentityVerificationConflict("a conflicting verified identity already occupies this scope") from exc
        except ValidationError as exc:
            raise IdentityVerificationError("verification reference or identity data is invalid") from exc
        return WhatsAppStudentIdentityLink.model_validate(document), created

    async def preview_revocation(self, identity_linkage_id: str) -> WhatsAppStudentIdentityLink:
        document = await self.identities.find_linkage_by_id(identity_linkage_id)
        if document is None:
            raise IdentityVerificationError("identity linkage was not found")
        linkage = WhatsAppStudentIdentityLink.model_validate(document)
        self._require_configured_scope(linkage.business_account_id, linkage.receiving_phone_number_id)
        return linkage

    async def revoke_linkage(
        self,
        identity_linkage_id: str,
        *,
        explicit_operator_approval: bool,
        now: datetime | None = None,
    ) -> WhatsAppStudentIdentityLink:
        if explicit_operator_approval is not True:
            raise IdentityApprovalRequired("explicit trusted-operator approval is required")
        linkage = await self.preview_revocation(identity_linkage_id)
        document = await self.identities.revoke_linkage(identity_linkage_id, now=now)
        if document is None:
            raise IdentityVerificationError("identity linkage was not found")
        return WhatsAppStudentIdentityLink.model_validate(document)

    async def _resolve_request(self, *, receiving_phone_number_id, message_id, student_id):
        self._require_configured_scope(self.business_account_id, receiving_phone_number_id)
        try:
            object_id = ObjectId(student_id)
        except Exception as exc:
            raise IdentityVerificationError("student ID is invalid") from exc
        student = await self.students.get_student_by_id(object_id)
        if student is None:
            raise IdentityVerificationError("student profile was not found")
        message = await self.incoming_messages.get_by_message_id(receiving_phone_number_id, message_id)
        if message is None:
            raise StoredMessageNotFound("stored incoming message was not found in this receiving-phone scope")
        if message.identity_conflict:
            raise IdentityVerificationError("stored sender identity is conflicting or ambiguous")
        if (
            message.business_account_id != self.business_account_id
            or message.receiving_phone_number_id != self.receiving_phone_number_id
        ):
            raise IdentityVerificationError("stored message does not match the configured account scope")

        phone = normalize_phone(message.sender_phone_number) if message.sender_phone_number else None
        if phone is not None and not re.fullmatch(r"\+[1-9]\d{7,14}", phone):
            raise IdentityVerificationError("stored sender phone number is invalid")
        if message.business_scoped_user_id:
            kind = "business_scoped_user_id"
            key = message.business_scoped_user_id
        elif phone:
            kind = "phone_number"
            key = phone
        else:
            raise IdentityVerificationError("stored message has no usable sender identity")

        if phone is not None and normalize_phone(student.get("phone_number", "")) != phone:
            raise IdentityVerificationConflict("sender phone does not match the selected student profile")
        return message, student, kind, key, phone

    def _require_configured_scope(self, business_account_id, receiving_phone_number_id):
        if (
            business_account_id != self.business_account_id
            or receiving_phone_number_id != self.receiving_phone_number_id
        ):
            raise IdentityVerificationError("account scope does not match configured WhatsApp settings")
