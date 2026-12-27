"""Retrieve minimal, owner-scoped context for authorized agent requests."""

from app.database.student_repository import StudentRepository
from app.schemas.ai_agent import AcademicContextRecord, StudentAgentContext, StudyPreferences
from app.services.academic_management_service import AcademicManagementService
from app.services.exam_management_service import ExamManagementService


class AcademicContextService:
    def __init__(
        self,
        students: StudentRepository,
        academics: AcademicManagementService,
        exams: ExamManagementService,
    ):
        self.students = students
        self.academics = academics
        self.exams = exams

    async def get_context(self, student_id: str) -> StudentAgentContext:
        from bson import ObjectId

        if not ObjectId.is_valid(student_id):
            raise ValueError("student context could not be authorized")
        student = await self.students.get_student_by_id(ObjectId(student_id))
        if student is None:
            raise ValueError("student context could not be authorized")
        tasks = await self.academics.list(student_id, "task", status="open", limit=100)
        assignments = await self.academics.list(student_id, "assignment", status="open", limit=100)
        exams = await self.exams.list(student_id, period="upcoming", limit=100)
        profile_preferences = student.get("preferences", {}) or {}
        preferences = StudyPreferences(
            study_start=str(profile_preferences.get("study_start", "08:00")),
            study_end=str(profile_preferences.get("study_end", "20:00")),
            language=str(profile_preferences.get("language", "en")),
        )
        return StudentAgentContext(
            student_id=student_id,
            subjects=list(student.get("subjects", [])),
            department=student.get("department"),
            semester=student.get("semester"),
            timezone=student.get("timezone", "Asia/Kolkata"),
            study_preferences=preferences,
            relevant_academic_information=[
                f"Upcoming exam: {exam.title} ({exam.subject}) on {exam.exam_date.isoformat()}"
                for exam in exams[:20]
            ],
            tasks=[_context_record(item) for item in tasks],
            assignments=[_context_record(item) for item in assignments],
            exams=[AcademicContextRecord(
                reference=item.title,
                title=item.title,
                subject=item.subject,
                due_date=item.exam_date,
                status=item.preparation_status,
            ) for item in exams],
        )


def _context_record(item) -> AcademicContextRecord:
    return AcademicContextRecord(
        reference=item.title,
        title=item.title,
        subject=item.subject,
        due_date=item.due_date,
        status=item.status,
    )
