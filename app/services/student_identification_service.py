"""Internal, non-disclosing student profile matching for WhatsApp messages."""

from typing import Literal

from bson import ObjectId
from pydantic import BaseModel

from app.database.student_repository import StudentRepository
from app.database.whatsapp_student_identity_repository import WhatsAppStudentIdentityRepository
from app.schemas.whatsapp import StoredWhatsAppIncomingMessage
from app.services.phone_normalization import normalize_phone

IdentificationStatus = Literal[
    "existing_student_profile_match",
    "unknown_student",
    "missing_sender_identity",
    "identity_conflict_or_ambiguity",
]


class StudentIdentificationResult(BaseModel):
    status: IdentificationStatus
    matched_student_id: str | None = None
    linkage_status: Literal["unverified", "verified"] = "unverified"


class StudentIdentificationService:
    def __init__(
        self,
        student_repository: StudentRepository,
        identity_repository: WhatsAppStudentIdentityRepository | None = None,
    ):
        self.student_repository = student_repository
        self.identity_repository = identity_repository

    async def identify(self, message: StoredWhatsAppIncomingMessage) -> StudentIdentificationResult:
        if message.identity_conflict:
            return StudentIdentificationResult(status="identity_conflict_or_ambiguity")

        phone_match = None
        if message.sender_phone_number:
            normalized_phone = normalize_phone(message.sender_phone_number)
            matches = await self.student_repository.find_students_by_normalized_phone(normalized_phone)
            if len(matches) > 1:
                return StudentIdentificationResult(status="identity_conflict_or_ambiguity")
            if matches:
                phone_match = matches[0]

        verified_student = None
        scoped_id = message.business_scoped_user_id
        business_id = message.business_account_id
        receiver_id = message.receiving_phone_number_id
        identity_kind = "business_scoped_user_id" if scoped_id else "phone_number"
        identity_key = scoped_id or (
            normalize_phone(message.sender_phone_number) if message.sender_phone_number else None
        )
        if (
            identity_key
            and business_id
            and receiver_id
            and self.identity_repository is not None
        ):
            link = await self.identity_repository.find_active_verified_identity(
                business_account_id=business_id,
                receiving_phone_number_id=receiver_id,
                identity_kind=identity_kind,
                identity_key=identity_key,
            )
            if link is not None:
                linked_id = link.get("student_id")
                try:
                    object_id = linked_id if isinstance(linked_id, ObjectId) else ObjectId(str(linked_id))
                except Exception:
                    return StudentIdentificationResult(status="identity_conflict_or_ambiguity")
                verified_student = await self.student_repository.get_student_by_id(object_id)
                if verified_student is None:
                    return StudentIdentificationResult(status="identity_conflict_or_ambiguity")
                if link.get("verification_status") != "verified" or not link.get("is_active", False):
                    return StudentIdentificationResult(status="identity_conflict_or_ambiguity")

        if phone_match is not None and verified_student is not None:
            if phone_match.get("_id") != verified_student.get("_id"):
                return StudentIdentificationResult(status="identity_conflict_or_ambiguity")

        match = verified_student or phone_match
        if match is not None:
            return StudentIdentificationResult(
                status="existing_student_profile_match",
                matched_student_id=str(match["_id"]),
                linkage_status="verified" if verified_student is not None else "unverified",
            )
        if not message.sender_phone_number and not scoped_id:
            return StudentIdentificationResult(status="missing_sender_identity")
        return StudentIdentificationResult(status="unknown_student")
