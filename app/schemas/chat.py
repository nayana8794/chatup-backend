# chatup/backend/app/schemas/chat.py
import uuid
from typing import Optional, Dict, List
from datetime import datetime
from pydantic import BaseModel
from app.models.chat import RoomType


class ChatRoomResponse(BaseModel):
    id: uuid.UUID
    name: str
    room_type: RoomType
    last_message: Optional[str] = None
    last_message_time: Optional[datetime] = None
    unread_count: int = 0

    class Config:
        from_attributes = True


class MessageResponse(BaseModel):
    id: uuid.UUID
    room_id: uuid.UUID
    sender_id: Optional[uuid.UUID] = None
    sender_name: str
    sender_role: str
    content: str
    created_at: datetime
    is_edited: bool = False
    edited_at: Optional[datetime] = None
    is_deleted: bool = False
    reactions: Dict[str, List[str]] = {}
    reply_to_id: Optional[uuid.UUID] = None
    reply_snippet: Optional[str] = None

    class Config:
        from_attributes = True


class CreateDirectChatRequest(BaseModel):
    target_user_id: uuid.UUID


class SendMessageRequest(BaseModel):
    content: str
    reply_to_id: Optional[uuid.UUID] = None

class EditMessageRequest(BaseModel):
    content: str


class ReactMessageRequest(BaseModel):
    emoji: str