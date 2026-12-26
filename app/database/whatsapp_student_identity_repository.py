"""MongoDB repository for fully scoped, operator-approved identity links."""

from datetime import datetime, timezone

from pymongo import ASCENDING, ReturnDocument
from pymongo.errors import DuplicateKeyError, OperationFailure

from app.schemas.whatsapp_identity import WhatsAppStudentIdentityLink


class IdentityLinkConflict(Exception):
    """An active scoped identity is already linked differently or is incomplete."""


class WhatsAppStudentIdentityRepository:
    def __init__(self, database):
        self.collection = database["whatsapp_student_identity_links"]

    async def ensure_indexes(self) -> None:
        # Replace the earlier under-scoped index. It neither distinguished identity
        # kinds nor receiving phone IDs and could block safe scoped linkages.
        if hasattr(self.collection, "index_information"):
            indexes = await self.collection.index_information()
            if "uq_whatsapp_identity_business_user" in indexes:
                try:
                    await self.collection.drop_index("uq_whatsapp_identity_business_user")
                except OperationFailure as exc:
                    if exc.code != 27:  # Another application instance already removed it.
                        raise
        await self.collection.create_index(
            [
                ("business_account_id", ASCENDING),
                ("receiving_phone_number_id", ASCENDING),
                ("identity_kind", ASCENDING),
                ("identity_key", ASCENDING),
            ],
            unique=True,
            partialFilterExpression={
                "is_active": True,
                "receiving_phone_number_id": {"$type": "string"},
                "identity_kind": {"$type": "string"},
                "identity_key": {"$type": "string"},
            },
            name="uq_active_scoped_whatsapp_identity",
        )
        await self.collection.create_index(
            [("identity_linkage_id", ASCENDING)],
            unique=True,
            partialFilterExpression={"identity_linkage_id": {"$type": "string"}},
            name="uq_whatsapp_identity_linkage_id",
        )
        await self.collection.create_index(
            [
                ("student_id", ASCENDING),
                ("business_account_id", ASCENDING),
                ("receiving_phone_number_id", ASCENDING),
            ],
            name="ix_whatsapp_identity_student_scope",
        )

    @staticmethod
    def identity_query(
        *,
        business_account_id: str,
        receiving_phone_number_id: str,
        identity_kind: str,
        identity_key: str,
    ) -> dict:
        return {
            "business_account_id": business_account_id,
            "receiving_phone_number_id": receiving_phone_number_id,
            "identity_kind": identity_kind,
            "identity_key": identity_key,
        }

    async def find_active_verified_identity(
        self,
        *,
        business_account_id: str,
        receiving_phone_number_id: str,
        identity_kind: str,
        identity_key: str,
        now: datetime | None = None,
    ) -> dict | None:
        now = now or datetime.now(timezone.utc)
        return await self.collection.find_one(
            {
                **self.identity_query(
                    business_account_id=business_account_id,
                    receiving_phone_number_id=receiving_phone_number_id,
                    identity_kind=identity_kind,
                    identity_key=identity_key,
                ),
                "verification_status": "verified",
                "is_active": True,
                "verified_at": {"$lte": now},
                "$or": [
                    {"revalidate_at": {"$exists": False}},
                    {"revalidate_at": None},
                    {"revalidate_at": {"$gt": now}},
                ],
            }
        )

    async def find_verified_link(
        self,
        business_account_id: str,
        business_scoped_user_id: str,
        receiving_phone_number_id: str | None = None,
    ) -> dict | None:
        """Compatibility lookup that trusts only a complete receiving-phone scope."""
        if not receiving_phone_number_id:
            return None
        return await self.find_active_verified_identity(
            business_account_id=business_account_id,
            receiving_phone_number_id=receiving_phone_number_id,
            identity_kind="business_scoped_user_id",
            identity_key=business_scoped_user_id,
        )

    async def find_by_student_and_scope(
        self,
        student_id: str,
        business_account_id: str,
        receiving_phone_number_id: str,
        *,
        active_only: bool = True,
    ) -> list[dict]:
        query = {
            "student_id": student_id,
            "business_account_id": business_account_id,
            "receiving_phone_number_id": receiving_phone_number_id,
        }
        if active_only:
            query.update({"verification_status": "verified", "is_active": True})
        cursor = self.collection.find(query)
        return await cursor.to_list(length=100)

    async def find_identity_record(self, **identity_scope) -> dict | None:
        return await self.collection.find_one(self.identity_query(**identity_scope))

    async def find_linkage_by_id(self, identity_linkage_id: str) -> dict | None:
        return await self.collection.find_one({"identity_linkage_id": identity_linkage_id})

    async def create_verified_linkage(
        self,
        linkage: WhatsAppStudentIdentityLink,
        *,
        now: datetime | None = None,
    ) -> tuple[dict, bool]:
        now = now or datetime.now(timezone.utc)
        query = self.identity_query(
            business_account_id=linkage.business_account_id,
            receiving_phone_number_id=linkage.receiving_phone_number_id,
            identity_kind=linkage.identity_kind,
            identity_key=linkage.identity_key,
        )
        existing = await self.collection.find_one({**query, "is_active": True})
        if existing is not None:
            valid_until = existing.get("revalidate_at")
            if valid_until is not None and valid_until <= now:
                await self.collection.find_one_and_update(
                    {
                        **query,
                        "identity_linkage_id": existing.get("identity_linkage_id"),
                        "is_active": True,
                        "revalidate_at": {"$lte": now},
                    },
                    {"$set": {"is_active": False, "updated_at": now}},
                    return_document=ReturnDocument.AFTER,
                )
            else:
                try:
                    existing_model = WhatsAppStudentIdentityLink.model_validate(existing)
                except Exception as exc:
                    raise IdentityLinkConflict("an incomplete legacy identity occupies this scope") from exc
                if (
                    existing_model.verification_status == "verified"
                    and existing_model.student_id == linkage.student_id
                    and existing_model.is_active
                ):
                    return existing, False
                raise IdentityLinkConflict("the scoped identity is already linked to another student")

        document = linkage.model_copy(update={"verified_at": linkage.verified_at or now, "created_at": now, "updated_at": now}).model_dump(mode="python")
        try:
            await self.collection.insert_one(document)
            return document, True
        except DuplicateKeyError as exc:
            current = await self.collection.find_one({**query, "is_active": True})
            if current is not None:
                try:
                    current_model = WhatsAppStudentIdentityLink.model_validate(current)
                except Exception:
                    raise IdentityLinkConflict("an incomplete identity occupies this scope") from exc
                valid_until = current_model.revalidate_at
                if (
                    current_model.verification_status == "verified"
                    and current_model.student_id == linkage.student_id
                    and (valid_until is None or valid_until > now)
                ):
                    return current, False
                raise IdentityLinkConflict("the scoped identity is already linked to another student") from exc
            raise

    async def revoke_linkage(
        self,
        identity_linkage_id: str,
        *,
        now: datetime | None = None,
    ) -> dict | None:
        now = now or datetime.now(timezone.utc)
        current = await self.find_linkage_by_id(identity_linkage_id)
        if current is None:
            return None
        if current.get("verification_status") == "revoked":
            return current
        updated = await self.collection.find_one_and_update(
            {
                "identity_linkage_id": identity_linkage_id,
                "verification_status": "verified",
                "is_active": True,
            },
            {
                "$set": {
                    "verification_status": "revoked",
                    "is_active": False,
                    "revoked_at": now,
                    "updated_at": now,
                }
            },
            return_document=ReturnDocument.AFTER,
        )
        return updated or await self.find_linkage_by_id(identity_linkage_id)
