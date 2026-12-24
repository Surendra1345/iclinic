"""Request / response schemas for the chat and front-desk dashboard endpoints."""
from typing import Optional

from pydantic import BaseModel, Field

from src.config.settings import settings

# Chat and voice sessions are identified by this id; limiting its shape keeps junk out of the database.
SESSION_ID_PATTERN = r"^[A-Za-z0-9_-]{1,64}$"


class ChatMessageRequest(BaseModel):
    message: str = Field(max_length=settings.CHAT_MAX_MESSAGE_CHARS)
    patient_phone: Optional[str] = Field(default=None, max_length=30)
    patient_name: Optional[str] = Field(default=None, max_length=120)
    patient_email: Optional[str] = Field(default=None, max_length=254)
    session_id: Optional[str] = Field(default=None, pattern=SESSION_ID_PATTERN)
    generate_audio: Optional[bool] = False


class AppointmentResponse(BaseModel):
    id: str
    patient_name: str
    patient_phone: str
    doctor_name: str
    specialty: str
    location_name: str
    location_address: str
    start_time: str
    end_time: str
    status: str
    created_at: str


class UpdateForwardedRequest(BaseModel):
    status: str = "contacted"  # "pending", "contacted", "resolved"
    notes: Optional[str] = None
