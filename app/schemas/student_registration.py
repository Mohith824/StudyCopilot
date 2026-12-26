"""Internal structured results for deterministic conversational registration."""

from pydantic import BaseModel

from app.schemas.whatsapp_conversation import ConversationState


class StudentRegistrationResult(BaseModel):
    conversation_id: str | None = None
    previous_state: ConversationState | None = None
    current_state: ConversationState = ConversationState.NEW
    reply_text: str
    registration_completed: bool = False
    student_id: str | None = None
