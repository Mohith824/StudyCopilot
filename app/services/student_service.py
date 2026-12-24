"""Student profile business rules and safe repository operations."""

from bson import ObjectId
from pymongo.errors import DuplicateKeyError, PyMongoError

from app.database.student_repository import StudentRepository


class StudentNotFound(Exception):
    pass


class DuplicatePhone(Exception):
    pass


class InvalidStudentId(Exception):
    pass


def normalize_phone(phone: str) -> str:
    return "+" + "".join(ch for ch in phone if ch.isdigit())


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
