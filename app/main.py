"""FastAPI application entry point."""

from fastapi import FastAPI

from app.api.health import router as health_router
from app.api.students import router as students_router
from app.api.whatsapp_webhook import router as whatsapp_webhook_router
from app.config import settings
from app.database.connection import lifespan

app = FastAPI(
    title=settings.app_name,
    version=settings.app_version,
    description=settings.app_description,
    lifespan=lifespan,
)


@app.get("/")
def read_root() -> dict[str, str]:
    return {"message": "Welcome to StudyPilot", "status": "running"}


app.include_router(health_router)
app.include_router(students_router)
app.include_router(whatsapp_webhook_router)
