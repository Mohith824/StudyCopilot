"""Student profile business rules and safe repository operations."""

from bson import ObjectId
from pymongo.errors import DuplicateKeyError, PyMongoError

from app.database.student_repository import StudentRepository
from app.services.phone_normalization import normalize_phone


class StudentNotFound(Exception):
    pass


class DuplicatePhone(Exception):
    pass


class InvalidStudentId(Exception):
    pass


def to_response(document: dict) -> dict:
    result = dict(document)
    result["id"] = str(result.pop("_id"))
    return result


class StudentService:
    def __init__(self, repository: StudentRepository):
        self.repository = repository

    async def create(self, data: dict) -> dict:
        data["phone_number"] = normalize_phone(data["phone_number"])
        try:
            return to_response(await self.repository.create_student(data))
        except DuplicateKeyError as exc:
            raise DuplicatePhone from exc
        except PyMongoError:
            raise

    async def create_for_registration(self, data: dict, operation_id: str) -> tuple[dict, bool]:
        """Idempotently create or recover a profile for one registration operation."""
        data = {**data, "phone_number": normalize_phone(data["phone_number"])}
        existing = await self.repository.get_student_by_registration_operation_id(operation_id)
        if existing is not None:
            return to_response(existing), False
        try:
            document = await self.repository.create_student(
                data,
                registration_operation_id=operation_id,
            )
            return to_response(document), True
        except DuplicateKeyError as exc:
            # Only this operation's persisted marker proves a prior successful attempt.
            existing = await self.repository.get_student_by_registration_operation_id(operation_id)
            if existing is not None:
                return to_response(existing), False
            raise DuplicatePhone from exc

    async def get_by_registration_operation_id(self, operation_id: str) -> dict | None:
        """Read an exact operation marker for safe registration recovery."""
        document = await self.repository.get_student_by_registration_operation_id(operation_id)
        return to_response(document) if document is not None else None

    async def get(self, student_id: str) -> dict:
        oid = self._object_id(student_id)
        document = await self.repository.get_student_by_id(oid)
        if document is None:
            raise StudentNotFound
        return to_response(document)

    async def update(self, student_id: str, data: dict) -> dict:
        oid = self._object_id(student_id)
        if "phone_number" in data:
            data["phone_number"] = normalize_phone(data["phone_number"])
        try:
            document = await self.repository.update_student(oid, data)
        except DuplicateKeyError as exc:
            raise DuplicatePhone from exc
        if document is None:
            raise StudentNotFound
        return to_response(document)

    async def delete(self, student_id: str) -> None:
        oid = self._object_id(student_id)
        if not await self.repository.delete_student(oid):
            raise StudentNotFound

    @staticmethod
    def _object_id(value: str) -> ObjectId:
        if not ObjectId.is_valid(value):
            raise InvalidStudentId
        return ObjectId(value)
