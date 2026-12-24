"""Public API tests for the root and health endpoints."""

from fastapi.testclient import TestClient
from app.database.connection import get_database

from app.main import app

client = TestClient(app)


def test_root_returns_welcome_message() -> None:
    response = client.get("/")

    assert response.status_code == 200
    assert response.json() == {"message": "Welcome to StudyPilot", "status": "running"}


def test_health_returns_healthy_status() -> None:
    response = client.get("/health")

    assert response.status_code == 200
    assert response.json() == {"status": "healthy"}


def test_nonexistent_route_returns_404() -> None:
    response = client.get("/this-route-does-not-exist")

    assert response.status_code == 404


def test_database_readiness_is_503_when_not_configured() -> None:
    response = client.get("/health/db")

    assert response.status_code == 503
    assert response.json() == {"detail": "Database is unavailable"}


def test_database_readiness_returns_200_with_test_double() -> None:
    class AvailableDatabase:
        async def command(self, command: str) -> dict[str, int]:
            assert command == "ping"
            return {"ok": 1}

    app.dependency_overrides[get_database] = lambda: AvailableDatabase()
    try:
        response = client.get("/health/db")
    finally:
        app.dependency_overrides.clear()

    assert response.status_code == 200
    assert response.json() == {"status": "ready"}


def test_database_readiness_returns_503_when_ping_fails() -> None:
    from pymongo.errors import ConnectionFailure

    class UnavailableDatabase:
        async def command(self, command: str) -> None:
            raise ConnectionFailure("test failure")

    app.dependency_overrides[get_database] = lambda: UnavailableDatabase()
    try:
        response = client.get("/health/db")
    finally:
        app.dependency_overrides.clear()

    assert response.status_code == 503
    assert response.json() == {"status": "unavailable"}
