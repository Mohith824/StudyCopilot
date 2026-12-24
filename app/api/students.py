"""Local development endpoints for student profile management."""

from typing import Annotated

from fastapi import APIRouter, Depends, HTTPException, Response, status
from pymongo.errors import PyMongoError

from app.database.connection import get_database
from app.database.student_repository import StudentRepository
from app.schemas.student import StudentCreate, StudentResponse, StudentUpdate
from app.services.student_service import (
    DuplicatePhone,
    InvalidStudentId,
    StudentNotFound,
    StudentService,
)

router = APIRouter(prefix="/api/students", tags=["students"])


def get_student_service(database=Depends(get_database)) -> StudentService:
    return StudentService(StudentRepository(database))


Service = Annotated[StudentService, Depends(get_student_service)]


def raise_http_error(exc: Exception) -> None:
    if isinstance(exc, InvalidStudentId):
        raise HTTPException(status_code=400, detail="Malformed student ID") from exc
    if isinstance(exc, StudentNotFound):
        raise HTTPException(status_code=404, detail="Student not found") from exc
    if isinstance(exc, DuplicatePhone):
        raise HTTPException(status_code=409, detail="Phone number already exists") from exc
    if isinstance(exc, PyMongoError):
        raise HTTPException(status_code=503, detail="Database is unavailable") from exc
    raise exc


@router.post("", response_model=StudentResponse, status_code=status.HTTP_201_CREATED)
async def create_student(payload: StudentCreate, service: Service):
    try:
        return await service.create(payload.model_dump(mode="json"))
    except (DuplicatePhone, PyMongoError) as exc:
        raise_http_error(exc)


@router.get("/{student_id}", response_model=StudentResponse)
async def read_student(student_id: str, service: Service):
    try:
        return await service.get(student_id)
    except (InvalidStudentId, StudentNotFound, PyMongoError) as exc:
        raise_http_error(exc)


@router.patch("/{student_id}", response_model=StudentResponse)
async def update_student(student_id: str, payload: StudentUpdate, service: Service):
    try:
        changes = payload.model_dump(mode="json", exclude_unset=True)
        return await service.update(student_id, changes)
    except (InvalidStudentId, StudentNotFound, DuplicatePhone, PyMongoError) as exc:
        raise_http_error(exc)


@router.delete("/{student_id}", status_code=status.HTTP_204_NO_CONTENT)
async def delete_student(student_id: str, service: Service) -> Response:
    try:
        await service.delete(student_id)
    except (InvalidStudentId, StudentNotFound, PyMongoError) as exc:
        raise_http_error(exc)
    return Response(status_code=status.HTTP_204_NO_CONTENT)
