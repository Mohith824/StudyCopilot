"""FastAPI application entry point."""

from fastapi import FastAPI

from app.api.health import router as health_router
from app.config import settings

app = FastAPI(
    title=settings.app_name,
    version=settings.app_version,
    description=settings.app_description,
)


@app.get("/")
def read_root() -> dict[str, str]:
    return {"message": "Welcome to StudyPilot", "status": "running"}


app.include_router(health_router)
