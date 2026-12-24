"""Request schemas for the browser voice assistant endpoints."""
from typing import Optional

from pydantic import BaseModel, Field

from src.config.settings import settings


class TTSRequest(BaseModel):
    text: str = Field(max_length=settings.TTS_MAX_CHARS)
    language: Optional[str] = Field(default="en-IN", pattern=r"^[a-z]{2}-[A-Z]{2}$")
