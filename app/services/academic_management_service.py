"""Student-scoped task and assignment business rules."""

from datetime import date, datetime, timezone
import hashlib
import json
import re
from zoneinfo import ZoneInfo

from bson import ObjectId
from pymongo.errors import DuplicateKeyError

from app.database.academic_record_repository import AcademicRecordRepository
from app.database.student_repository import StudentRepository
from app.schemas.academic import AcademicRecordCreate, AcademicRecordResponse, AcademicRecordUpdate


class AcademicRecordNotFound(Exception):
    pass


class AmbiguousAcademicReference(Exception):
    pass


class InvalidAcademicReference(Exception):
    pass


class AcademicValidationError(Exception):
    pass


class AcademicOperationConflict(Exception):
    pass


class AcademicManagementService:
    def __init__(self, repository: AcademicRecordRepository, students: StudentRepository):
        self.repository = repository
        self.students = students

    async def create(
        self,
        student_id: str,
        record_type: str,
        data: AcademicRecordCreate,
        operation_id: str,
    ) -> AcademicRecordResponse:
        owner = await self._student(student_id)
        self._require_operation_id(operation_id)
        if record_type not in {"task", "assignment"}:
            raise AcademicValidationError("unsupported academic record type")
        values = data.model_dump(mode="json")
        values["subject"] = self._canonical_subject(
            owner, data.subject, required=record_type == "assignment"
        )
        if data.due_time is not None and data.due_date is None:
            raise AcademicValidationError("a due time requires a due date")
        operation_hash = _digest({"record_type": record_type, **values})
        existing = await self.repository.get_by_operation(owner["_id"], operation_id)
        if existing is not None:
            if existing.get("operation_hash") != operation_hash:
                raise AcademicOperationConflict
            return _academic_response(existing)
        now = datetime.now(timezone.utc)
        document = {
            **values,
            "student_id": owner["_id"],
            "record_type": record_type,
            "priority": data.priority,
            "status": "pending",
            "created_at": now,
            "updated_at": now,
            "completed_at": None,
            "is_deleted": False,
            "operation_id": operation_id,
            "operation_hash": operation_hash,
        }
        try:
            await self.repository.create(document)
        except DuplicateKeyError:
            existing = await self.repository.get_by_operation(owner["_id"], operation_id)
            if existing is None or existing.get("operation_hash") != operation_hash:
                raise AcademicOperationConflict from None
            document = existing
        return _academic_response(document)

    async def list(
        self,
        student_id: str,
        record_type: str,
        *,
        status: str = "all",
        subject: str | None = None,
        due_from: date | None = None,
        due_to: date | None = None,
        time_filter: str = "all",
        limit: int = 100,
    ) -> list[AcademicRecordResponse]:
        owner = await self._student(student_id)
        if record_type not in {"task", "assignment"}:
            raise AcademicValidationError("unsupported academic record type")
        if status not in {"all", "open", "completed", "pending", "in_progress"}:
            raise AcademicValidationError("invalid academic status filter")
        if time_filter not in {"all", "upcoming", "overdue"}:
            raise AcademicValidationError("invalid deadline filter")
        if due_from is not None and due_to is not None and due_from > due_to:
            raise AcademicValidationError("due_from must not be after due_to")
        if time_filter == "overdue" and status == "completed":
            raise AcademicValidationError("completed records cannot be filtered as overdue")
        query: dict = {"student_id": owner["_id"], "record_type": record_type, "is_deleted": {"$ne": True}}
        if status == "open":
            query["status"] = {"$in": ["pending", "in_progress"]}
        elif status != "all":
            query["status"] = status
        if subject:
            query["subject"] = self._canonical_subject(owner, subject, required=True)
        if due_from is not None or due_to is not None:
            deadline: dict = {}
            if due_from is not None:
                deadline["$gte"] = due_from.isoformat()
            if due_to is not None:
                deadline["$lte"] = due_to.isoformat()
            query["due_date"] = deadline
        if time_filter in {"upcoming", "overdue"}:
            local_today = datetime.now(ZoneInfo(owner.get("timezone", "Asia/Kolkata"))).date().isoformat()
            if status == "all":
                query["status"] = {"$in": ["pending", "in_progress"]}
            deadline_filter = query.setdefault("due_date", {})
            if time_filter == "upcoming":
                deadline_filter["$gte"] = max(deadline_filter.get("$gte", local_today), local_today)
            else:
                deadline_filter["$lt"] = local_today
                query.setdefault("status", {"$in": ["pending", "in_progress"]})
        documents = await self.repository.list_records(query, limit=limit)
        return [_academic_response(doc) for doc in documents]

    async def update(
        self,
        student_id: str,
        record_type: str,
        reference: str,
        changes: AcademicRecordUpdate,
        operation_id: str,
    ) -> AcademicRecordResponse:
        owner = await self._student(student_id)
        self._require_operation_id(operation_id)
        if record_type not in {"task", "assignment"}:
            raise AcademicValidationError("unsupported academic record type")
        query = await self._resolve(owner["_id"], record_type, reference)
        if query is None:
            raise AcademicRecordNotFound
        values = changes.model_dump(exclude_unset=True, mode="json")
        if "subject" in values:
            values["subject"] = self._canonical_subject(owner, changes.subject, required=False)
        current = await self.repository.collection.find_one(query, {"due_date": 1, "due_time": 1})
        effective_due_date = values.get("due_date", current.get("due_date") if current else None)
        effective_due_time = values.get("due_time", current.get("due_time") if current else None)
        if effective_due_time and not effective_due_date:
            raise AcademicValidationError("a due time requires a due date")
        changed = await self.repository.update({**query, "status": {"$ne": "completed"}}, values, operation_id)
        if changed is None:
            raise AcademicRecordNotFound
        return _academic_response(changed)

    async def complete(self, student_id: str, reference: str, operation_id: str) -> AcademicRecordResponse:
        owner = await self._student(student_id)
        self._require_operation_id(operation_id)
        query = await self._resolve(owner["_id"], "task", reference)
        if query is None:
            raise AcademicRecordNotFound
        changed = await self.repository.complete(query, operation_id)
        if changed is None:
            raise AcademicRecordNotFound
        return _academic_response(changed)

    async def delete(self, student_id: str, record_type: str, reference: str, operation_id: str) -> bool:
        owner = await self._student(student_id)
        self._require_operation_id(operation_id)
        if record_type not in {"task", "assignment"}:
            raise AcademicValidationError("unsupported academic record type")
        query = await self._resolve(owner["_id"], record_type, reference)
        if query is None:
            tombstones = await self.repository.find_reference(
                {
                    "student_id": owner["_id"], "record_type": record_type,
                    "is_deleted": True, "applied_operation_ids": operation_id,
                },
                reference,
            )
            if len(tombstones) == 1:
                return True
            if len(tombstones) > 1:
                raise AmbiguousAcademicReference
            raise AcademicRecordNotFound
        return await self.repository.soft_delete(query, operation_id) is not None

    async def _resolve(self, student_oid: ObjectId, record_type: str, reference: str) -> dict | None:
        clean = reference.strip()
        if not clean or ObjectId.is_valid(clean):
            raise InvalidAcademicReference
        matches = await self.repository.find_reference(
            {"student_id": student_oid, "record_type": record_type, "is_deleted": {"$ne": True}},
            clean,
        )
        if len(matches) > 1:
            raise AmbiguousAcademicReference
        return {"_id": matches[0]["_id"], "student_id": student_oid, "record_type": record_type} if matches else None

    async def _student(self, student_id: str) -> dict:
        if not ObjectId.is_valid(student_id):
            raise AcademicRecordNotFound
        student = await self.students.get_student_by_id(ObjectId(student_id))
        if student is None:
            raise AcademicRecordNotFound
        return student

    @staticmethod
    def _canonical_subject(student: dict, value: str | None, *, required: bool) -> str | None:
        if value is None:
            if required:
                raise AcademicValidationError("subject is required")
            return None
        subjects = [subject.strip() for subject in student.get("subjects", []) if isinstance(subject, str)]
        matches = [subject for subject in subjects if subject.casefold() == value.strip().casefold()]
        if len(matches) != 1:
            raise AcademicValidationError("subject must match a subject on the student profile")
        return matches[0]

    @staticmethod
    def _require_operation_id(operation_id: str) -> None:
        if not operation_id or len(operation_id) > 128 or not re.fullmatch(r"[A-Za-z0-9_-]+", operation_id):
            raise AcademicValidationError("a valid mutation operation ID is required")


def _academic_response(document: dict) -> AcademicRecordResponse:
    result = dict(document)
    result["id"] = str(result.pop("_id"))
    result["student_id"] = str(result["student_id"])
    payload = {
        key: result[key]
        for key in AcademicRecordResponse.model_fields
        if key in result
    }
    return AcademicRecordResponse.model_validate_json(
        json.dumps(payload, default=lambda value: value.isoformat())
    )


def _digest(value: dict) -> str:
    return hashlib.sha256(json.dumps(value, sort_keys=True, separators=(",", ":")).encode()).hexdigest()
