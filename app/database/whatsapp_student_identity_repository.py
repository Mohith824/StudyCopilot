"""Read-only repository for explicitly verified, business-scoped identity links."""

from pymongo import ASCENDING


class WhatsAppStudentIdentityRepository:
    """Lookup only verified links; this phase intentionally cannot create links."""

    def __init__(self, database):
        self.collection = database["whatsapp_student_identity_links"]

    async def ensure_indexes(self) -> None:
        await self.collection.create_index(
            [
                ("business_account_id", ASCENDING),
                ("business_scoped_user_id", ASCENDING),
            ],
            unique=True,
            name="uq_whatsapp_identity_business_user",
        )

    async def find_verified_link(self, business_account_id: str, business_scoped_user_id: str) -> dict | None:
        return await self.collection.find_one(
            {
                "business_account_id": business_account_id,
                "business_scoped_user_id": business_scoped_user_id,
                "verified": True,
            }
        )
