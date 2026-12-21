"""Public API tests for the root and health endpoints."""

from fastapi.testclient import TestClient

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
