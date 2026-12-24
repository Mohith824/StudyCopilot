"""Student API tests use a small in-memory service double, never live MongoDB."""

from datetime import datetime, timezone

from bson import ObjectId
from fastapi.testclient import TestClient
import pytest

from app.api.students import get_student_service
from app.main import app

client = TestClient(app)


class MemoryService:
    def __init__(self):
        self.items = {}

    async def create(self, data):
        if any(item["phone_number"] == data["phone_number"] for item in self.items.values()):
            from app.services.student_service import DuplicatePhone

            raise DuplicatePhone
        oid = ObjectId()
        now = datetime.now(timezone.utc)
        item = {**data, "id": str(oid), "created_at": now, "updated_at": now}
        self.items[str(oid)] = item
        return item

    async def get(self, student_id):
        from app.services.student_service import InvalidStudentId, StudentNotFound

        if not ObjectId.is_valid(student_id):
            raise InvalidStudentId
        if student_id not in self.items:
            raise StudentNotFound
        return self.items[student_id]

    async def update(self, student_id, changes):
        item = await self.get(student_id)
        item.update(changes)
        item["updated_at"] = datetime.now(timezone.utc)
        return item

    async def delete(self, student_id):
        await self.get(student_id)
        del self.items[student_id]


memory_service = MemoryService()
client = TestClient(app)


@pytest.fixture(autouse=True)
def reset_student_service_override():
    memory_service.items.clear()
    app.dependency_overrides[get_student_service] = lambda: memory_service
    yield
    app.dependency_overrides.pop(get_student_service, None)


def payload(phone="+919876543210"):
    return {
        "name": "Asha Rao", "phone_number": phone, "department": "Computer Science",
        "semester": 3, "subjects": ["Math"], "timezone": "Asia/Kolkata",
        "preferences": {"study_start": "08:00", "study_end": "20:00", "language": "en"},
    }


def test_student_create_get_patch_delete_flow():
    created = client.post("/api/students", json=payload())
    assert created.status_code == 201
    student_id = created.json()["id"]
    assert created.json()["phone_number"] == "+919876543210"
    assert client.get(f"/api/students/{student_id}").status_code == 200
    changed = client.patch(f"/api/students/{student_id}", json={"department": "Physics"})
    assert changed.status_code == 200
    assert changed.json()["department"] == "Physics"
    assert changed.json()["name"] == "Asha Rao"
    assert client.delete(f"/api/students/{student_id}").status_code == 204


def test_invalid_profile_returns_422():
    invalid = payload()
    invalid["name"] = "  "
    assert client.post("/api/students", json=invalid).status_code == 422


def test_duplicate_phone_returns_409():
    assert client.post("/api/students", json=payload("+919876543211")).status_code == 201
    assert client.post("/api/students", json=payload("+919876543211")).status_code == 409


def test_invalid_and_missing_ids():
    assert client.get("/api/students/not-an-object-id").status_code == 400
    assert client.get(f"/api/students/{ObjectId()}").status_code == 404


def test_database_unavailable_returns_503():
    from app.database.connection import get_database

    app.dependency_overrides[get_database] = lambda: unavailable()
    try:
        response = client.get("/health/db")
    finally:
        app.dependency_overrides.pop(get_database, None)
    assert response.status_code == 503


def unavailable():
    from fastapi import HTTPException

    raise HTTPException(status_code=503, detail="Database is unavailable")
