"""Private local operator tool for WhatsApp identity approval and revocation."""

import asyncio

from pymongo import AsyncMongoClient

from app.config import settings
from app.database.student_repository import StudentRepository
from app.database.whatsapp_incoming_message_repository import WhatsAppIncomingMessageRepository
from app.database.whatsapp_student_identity_repository import WhatsAppStudentIdentityRepository
from app.services.whatsapp_identity_verification_service import (
    IdentityVerificationError,
    WhatsAppIdentityVerificationService,
)


def _configured_service(database):
    if not settings.whatsapp_business_account_id or not settings.whatsapp_phone_number_id:
        raise IdentityVerificationError(
            "WHATSAPP_BUSINESS_ACCOUNT_ID and WHATSAPP_PHONE_NUMBER_ID must be configured"
        )
    return WhatsAppIdentityVerificationService(
        WhatsAppIncomingMessageRepository(database),
        StudentRepository(database),
        WhatsAppStudentIdentityRepository(database),
        business_account_id=settings.whatsapp_business_account_id,
        receiving_phone_number_id=settings.whatsapp_phone_number_id,
    )


async def _link(service: WhatsAppIdentityVerificationService) -> None:
    receiver = input("Receiving phone number ID [configured default]: ").strip()
    receiver = receiver or settings.whatsapp_phone_number_id
    message_id = input("Stored WhatsApp message ID: ").strip()
    student_id = input("Student profile ID: ").strip()
    reference = input("Non-sensitive verification reference (case/ticket ID): ").strip()
    review = await service.preview_linkage(
        receiving_phone_number_id=receiver,
        message_id=message_id,
        student_id=student_id,
        verification_reference=reference,
    )
    print("\nLinkage review (no profile details):")
    print(f"  Message: {review.message_id}")
    print(f"  Student ID: {review.student_id}")
    print(f"  Business account: {review.business_account_id}")
    print(f"  Receiving phone ID: {review.receiving_phone_number_id}")
    print(f"  Identity kind: {review.identity_kind}")
    print(f"  Sender phone matches profile: {review.phone_matches_student_profile}")
    print(f"  Verification reference: {review.verification_reference}")
    print(f"  Revalidate by: {review.revalidate_at or 'not required for business-scoped ID'}")
    print("\nProceed only after independently verifying ownership using your trusted process.")
    if input("Type APPROVE to create this verified linkage: ").strip() != "APPROVE":
        print("No linkage was created.")
        return
    linkage, created = await service.approve_linkage(
        receiving_phone_number_id=receiver,
        message_id=message_id,
        student_id=student_id,
        verification_reference=reference,
        explicit_operator_approval=True,
    )
    print(f"Linkage {'created' if created else 'already existed'}: {linkage.identity_linkage_id}")


async def _revoke(service: WhatsAppIdentityVerificationService) -> None:
    linkage_id = input("Identity linkage ID to revoke: ").strip()
    linkage = await service.preview_revocation(linkage_id)
    print("\nRevocation review:")
    print(f"  Linkage ID: {linkage.identity_linkage_id}")
    print(f"  Student ID: {linkage.student_id}")
    print(f"  Business account: {linkage.business_account_id}")
    print(f"  Receiving phone ID: {linkage.receiving_phone_number_id}")
    print(f"  Identity kind: {linkage.identity_kind}")
    print(f"  Current status: {linkage.verification_status}")
    if input("Type REVOKE to revoke this linkage: ").strip() != "REVOKE":
        print("No linkage was revoked.")
        return
    revoked = await service.revoke_linkage(linkage_id, explicit_operator_approval=True)
    print(f"Linkage status: {revoked.verification_status}")


async def async_main() -> None:
    if not settings.mongodb_uri:
        raise SystemExit("MONGODB_URI must be configured for this local operator tool")
    client = AsyncMongoClient(
        settings.mongodb_uri,
        serverSelectionTimeoutMS=15000,
        connectTimeoutMS=15000,
        tz_aware=True,
    )
    try:
        await client.admin.command("ping")
        database = client[settings.mongodb_db_name]
        await WhatsAppStudentIdentityRepository(database).ensure_indexes()
        service = _configured_service(database)
        action = input("Action [link/revoke]: ").strip().lower()
        try:
            if action == "link":
                await _link(service)
            elif action == "revoke":
                await _revoke(service)
            else:
                print("Choose link or revoke. No changes were made.")
        except IdentityVerificationError as exc:
            print(f"Identity action rejected: {exc}")
        except Exception:
            print("Database operation could not be confirmed. Review the linkage state before retrying.")
    finally:
        await client.close()


def main() -> None:
    asyncio.run(async_main())


if __name__ == "__main__":
    main()
