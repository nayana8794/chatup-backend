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
    other_user_id: Optional[uuid.UUID] = None
    is_online: bool = False
    pinned_count: int = 0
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
    attachment_url: Optional[str] = None
    attachment_name: Optional[str] = None
    attachment_type: Optional[str] = None
    attachment_size: Optional[int] = None
    is_pinned: bool = False
    pinned_at: Optional[datetime] = None
    pinned_by_id: Optional[uuid.UUID] = None
    pinned_by_name: Optional[str] = None

    class Config:
        from_attributes = True


class RoomReadReceiptItem(BaseModel):
    user_id: uuid.UUID
    full_name: str
    last_read_at: datetime


class CreateDirectChatRequest(BaseModel):
    target_user_id: uuid.UUID


class SendMessageRequest(BaseModel):
    content: str
    reply_to_id: Optional[uuid.UUID] = None


class EditMessageRequest(BaseModel):
    content: str


class ReactMessageRequest(BaseModel):
    emoji: str


class PinMessageRequest(BaseModel):
    pinned: bool = True