"""Health check API route."""

from fastapi import APIRouter, Request
from fastapi.responses import JSONResponse

router = APIRouter(tags=["health"])


@router.get("/health")
def health_check() -> dict[str, str]:
    return {"status": "healthy"}


@router.get("/health/db")
async def database_health(request: Request) -> JSONResponse:
    """Report database readiness, without affecting basic app liveness."""
    database = getattr(request.app.state, "database", None)
    if database is None:
        return JSONResponse(status_code=503, content={"status": "unavailable"})
    try:
        await database.command("ping")
    except Exception:
        return JSONResponse(status_code=503, content={"status": "unavailable"})
    return JSONResponse(status_code=200, content={"status": "ready"})
