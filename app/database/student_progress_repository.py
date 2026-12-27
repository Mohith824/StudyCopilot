"""Owner-scoped read aggregation over canonical academic and plan repositories."""

from bson import ObjectId


class StudentProgressRepository:
    """Loads existing source records for analytics without copying them elsewhere."""

    def __init__(self, students, academics, plans):
        self.students = students
        self.academics = academics
        self.plans = plans

    async def load(self, student_id: str):
        if not ObjectId.is_valid(student_id):
            raise ValueError("verified student identifier is invalid")
        student = await self.students.get_student_by_id(ObjectId(student_id))
        if student is None:
            raise ValueError("verified student could not be found")
        tasks = await self.academics.list(student_id, "task", status="all", limit=500)
        assignments = await self.academics.list(student_id, "assignment", status="all", limit=500)
        plans = await self.plans.list_for_student(student_id, limit=1000)
        return student, tasks, assignments, plans
