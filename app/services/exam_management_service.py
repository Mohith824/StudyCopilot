"""Student-scoped exam management and timezone-aware date calculations."""

from datetime import date, datetime, timezone
import hashlib
import json
import re
from zoneinfo import ZoneInfo

from bson import ObjectId
from pymongo.errors import DuplicateKeyError

from app.database.exam_repository import ExamRepository
from app.database.student_repository import StudentRepository
from app.schemas.academic import ExamCreate, ExamResponse, ExamUpdate
from app.services.academic_management_service import (
    AcademicOperationConflict,
    AcademicRecordNotFound,
    AcademicValidationError,
    AmbiguousAcademicReference,
)


class ExamManagementService:
    def __init__(self, repository: ExamRepository, students: StudentRepository):
        self.repository = repository
        self.students = students

    async def add(self, student_id: str, data: ExamCreate, operation_id: str) -> ExamResponse:
        owner = await self._student(student_id)
        self._require_operation_id(operation_id)
        values = data.model_dump(mode="json")
        values["subject"] = _canonical_subject(owner, data.subject)
        operation_hash = _digest(values)
        existing = await self.repository.get_by_operation(owner["_id"], operation_id)
        if existing is not None:
            if existing.get("operation_hash") != operation_hash:
                raise AcademicOperationConflict
            return _exam_response(existing, owner.get("timezone", "Asia/Kolkata"))
        now = datetime.now(timezone.utc)
        document = {
            **values,
            "student_id": owner["_id"],
            "created_at": now,
            "updated_at": now,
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
        return _exam_response(document, owner.get("timezone", "Asia/Kolkata"))

    async def list(
        self,
        student_id: str,
        *,
        period: str = "upcoming",
        subject: str | None = None,
        from_date: date | None = None,
        to_date: date | None = None,
        limit: int = 100,
    ) -> list[ExamResponse]:
        owner = await self._student(student_id)
        if period not in {"all", "upcoming", "past"}:
            raise AcademicValidationError("invalid exam period")
        if from_date is not None and to_date is not None and from_date > to_date:
            raise AcademicValidationError("from_date must not be after to_date")
        query: dict = {"student_id": owner["_id"], "is_deleted": {"$ne": True}}
        if subject:
            query["subject"] = _canonical_subject(owner, subject)
        local_today = datetime.now(ZoneInfo(owner.get("timezone", "Asia/Kolkata"))).date()
        if period == "upcoming":
            query.setdefault("exam_date", {})["$gte"] = (from_date or local_today).isoformat()
        elif period == "past":
            query.setdefault("exam_date", {})["$lt"] = (to_date or local_today).isoformat()
        if from_date is not None:
            query.setdefault("exam_date", {})["$gte"] = from_date.isoformat()
        if to_date is not None:
            query.setdefault("exam_date", {})["$lte"] = to_date.isoformat()
        documents = await self.repository.list_exams(query, limit=limit)
        return [_exam_response(doc, owner.get("timezone", "Asia/Kolkata")) for doc in documents]

    async def update(
        self,
        student_id: str,
        reference: str,
        changes: ExamUpdate,
        operation_id: str,
    ) -> ExamResponse:
        owner = await self._student(student_id)
        self._require_operation_id(operation_id)
        query = await self._resolve(owner["_id"], reference)
        if query is None:
            raise AcademicRecordNotFound
        values = changes.model_dump(exclude_unset=True, mode="json")
        if "subject" in values:
            values["subject"] = _canonical_subject(owner, changes.subject)
        changed = await self.repository.update(query, values, operation_id)
        if changed is None:
            raise AcademicRecordNotFound
        return _exam_response(changed, owner.get("timezone", "Asia/Kolkata"))

    async def delete(self, student_id: str, reference: str, operation_id: str) -> bool:
        owner = await self._student(student_id)
        self._require_operation_id(operation_id)
        query = await self._resolve(owner["_id"], reference)
        if query is None:
            tombstones = await self.repository.find_reference(
                {
                    "student_id": owner["_id"], "is_deleted": True,
                    "applied_operation_ids": operation_id,
                },
                reference,
            )
            if len(tombstones) > 1:
                raise AmbiguousAcademicReference
            if len(tombstones) == 1:
                return True
            return False
        return await self.repository.soft_delete(query, operation_id) is not None

    async def _resolve(self, student_oid: ObjectId, reference: str) -> dict | None:
        clean = reference.strip()
        if not clean or ObjectId.is_valid(clean):
            raise AcademicRecordNotFound
        matches = await self.repository.find_reference(
            {"student_id": student_oid, "is_deleted": {"$ne": True}}, clean
        )
        if len(matches) > 1:
            raise AmbiguousAcademicReference
        return {"_id": matches[0]["_id"], "student_id": student_oid} if matches else None

    async def _student(self, student_id: str) -> dict:
        if not ObjectId.is_valid(student_id):
            raise AcademicRecordNotFound
        student = await self.students.get_student_by_id(ObjectId(student_id))
        if student is None:
            raise AcademicRecordNotFound
        return student

    @staticmethod
    def _require_operation_id(operation_id: str) -> None:
        if not operation_id or len(operation_id) > 128 or not re.fullmatch(r"[A-Za-z0-9_-]+", operation_id):
            raise AcademicValidationError("a valid mutation operation ID is required")


def _canonical_subject(student: dict, value: str) -> str:
    subjects = [subject.strip() for subject in student.get("subjects", []) if isinstance(subject, str)]
    matches = [subject for subject in subjects if subject.casefold() == value.strip().casefold()]
    if len(matches) != 1:
        raise AcademicValidationError("subject must match a subject on the student profile")
    return matches[0]


def _exam_response(document: dict, timezone_name: str) -> ExamResponse:
    result = dict(document)
    result["id"] = str(result.pop("_id"))
    result["student_id"] = str(result["student_id"])
    local_today = datetime.now(ZoneInfo(timezone_name)).date()
    exam_date = result["exam_date"]
    if isinstance(exam_date, str):
        exam_date = date.fromisoformat(exam_date)
        result["exam_date"] = exam_date
    result["days_remaining"] = (exam_date - local_today).days
    payload = {
        key: result[key]
        for key in ExamResponse.model_fields
        if key in result
    }
    payload["timezone"] = timezone_name
    return ExamResponse.model_validate_json(
        json.dumps(payload, default=lambda value: value.isoformat())
    )


def _digest(value: dict) -> str:
    return hashlib.sha256(json.dumps(value, sort_keys=True, separators=(",", ":")).encode()).hexdigest()
