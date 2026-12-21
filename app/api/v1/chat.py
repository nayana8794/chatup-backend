# chatup/backend/app/api/v1/chat.py
import os
import uuid
import asyncio
import logging
from datetime import datetime
from typing import List, Dict, Optional, Tuple
from fastapi import (
    APIRouter,
    Depends,
    HTTPException,
    WebSocket,
    WebSocketDisconnect,
    Query,
    BackgroundTasks,
    UploadFile,
    File,
    Form,
)
from sqlalchemy.ext.asyncio import AsyncSession
from sqlalchemy import select, and_, desc, func
from sqlalchemy.orm import aliased
from sqlalchemy.orm.attributes import flag_modified
import cloudinary.uploader
import jwt

from app.core.database import get_db, AsyncSessionLocal
from app.core.deps import get_current_user
from app.core.security import SECRET_KEY, ALGORITHM
from app.core.ws_manager import manager
from app.core.push_service import dispatch_push_to_users
from app.models.chat import (
    ChatRoom,
    ChatParticipant,
    ChatMessage,
    RoomType,
    ChatReadReceipt,
)
from app.models.user import User, UserRole
from app.schemas.chat import (
    ChatRoomResponse,
    MessageResponse,
    RoomReadReceiptItem,
    CreateDirectChatRequest,
    SendMessageRequest,
    EditMessageRequest,
    ReactMessageRequest,
    PinMessageRequest,
)

logger = logging.getLogger("uvicorn.error")

router = APIRouter(prefix="/chat", tags=["Real-time Chat"])

BOARD_ROLES = [
    UserRole.SUPER_ADMIN,
    UserRole.PRESIDENT,
    UserRole.VICE_PRESIDENT,
    UserRole.SECRETARY,
    UserRole.VICE_SECRETARY,
    UserRole.PLANNER,
    UserRole.VICE_PLANNER,
    UserRole.TREASURER,
    UserRole.VICE_TREASURER,
]

ADMIN_MODERATOR_ROLES = [
    UserRole.SUPER_ADMIN,
    UserRole.PRESIDENT,
    UserRole.VICE_PRESIDENT,
]

MAX_ATTACHMENT_BYTES = 15 * 1024 * 1024  # 15 MB
IMAGE_EXTENSIONS = {"jpg", "jpeg", "png", "webp", "gif"}
ALLOWED_EXTENSIONS = IMAGE_EXTENSIONS | {
    "pdf", "doc", "docx", "xls", "xlsx", "ppt", "pptx", "txt", "csv"
}


def _classify_attachment(filename: str, content_type: Optional[str]) -> Tuple[str, str]:
    ext = os.path.splitext(filename or "")[1].lower().replace(".", "")
    if ext not in ALLOWED_EXTENSIONS:
        raise HTTPException(
            status_code=400,
            detail="Unsupported file type. Allowed: images, PDF, Word, Excel, PowerPoint, TXT, CSV.",
        )
    if ext in IMAGE_EXTENSIONS or (content_type and content_type.startswith("image/")):
        return "image", ext
    if ext == "pdf":
        return "pdf", ext
    return "file", ext


def _build_last_message_preview(msg: Optional[ChatMessage]) -> Optional[str]:
    if not msg:
        return None
    if getattr(msg, "is_deleted", False):
        return "This message was deleted"
    if msg.content and msg.content.strip():
        return msg.content
    att_type = getattr(msg, "attachment_type", None)
    att_name = getattr(msg, "attachment_name", None)
    if att_type == "image":
        return f"Photo: {att_name or 'image'}"
    if att_name:
        return f"File: {att_name}"
    return ""


def _format_message_response(
    msg: ChatMessage,
    name: str,
    role: str,
    pinned_by_name: Optional[str] = None,
) -> MessageResponse:
    is_del = bool(getattr(msg, "is_deleted", False))
    raw_reactions: Dict[str, List[str]] = getattr(msg, "reactions", {}) or {}
    clean_reactions = {
        k: list(v) for k, v in raw_reactions.items() if isinstance(v, list) and len(v) > 0
    }
    return MessageResponse(
        id=msg.id,
        room_id=msg.room_id,
        sender_id=msg.sender_id,
        sender_name=name or "Unknown",
        sender_role=role or "MEMBER",
        content="This message was deleted" if is_del else msg.content,
        created_at=msg.created_at,
        is_edited=bool(getattr(msg, "is_edited", False)) and not is_del,
        edited_at=getattr(msg, "edited_at", None),
        is_deleted=is_del,
        reactions={} if is_del else clean_reactions,
        reply_to_id=None if is_del else getattr(msg, "reply_to_id", None),
        reply_snippet=None if is_del else getattr(msg, "reply_snippet", None),
        attachment_url=None if is_del else getattr(msg, "attachment_url", None),
        attachment_name=None if is_del else getattr(msg, "attachment_name", None),
        attachment_type=None if is_del else getattr(msg, "attachment_type", None),
        attachment_size=None if is_del else getattr(msg, "attachment_size", None),
        is_pinned=False if is_del else bool(getattr(msg, "is_pinned", False)),
        pinned_at=None if is_del else getattr(msg, "pinned_at", None),
        pinned_by_id=None if is_del else getattr(msg, "pinned_by_id", None),
        pinned_by_name=None if is_del else pinned_by_name,
    )


def _serialize_message_ws_payload(
    msg: ChatMessage,
    sender_name: str,
    sender_role: str,
    pinned_by_name: Optional[str] = None,
    event_type: str = "NEW_CHAT_MESSAGE",
) -> dict:
    resp = _format_message_response(msg, sender_name, sender_role, pinned_by_name)
    return {
        "type": event_type,
        "id": str(resp.id),
        "room_id": str(resp.room_id),
        "sender_id": str(resp.sender_id) if resp.sender_id else None,
        "sender_name": resp.sender_name,
        "sender_role": resp.sender_role,
        "content": resp.content,
        "created_at": resp.created_at.isoformat(),
        "is_edited": resp.is_edited,
        "edited_at": resp.edited_at.isoformat() if resp.edited_at else None,
        "is_deleted": resp.is_deleted,
        "reactions": resp.reactions,
        "reply_to_id": str(resp.reply_to_id) if resp.reply_to_id else None,
        "reply_snippet": resp.reply_snippet,
        "attachment_url": resp.attachment_url,
        "attachment_name": resp.attachment_name,
        "attachment_type": resp.attachment_type,
        "attachment_size": resp.attachment_size,
        "is_pinned": resp.is_pinned,
        "pinned_at": resp.pinned_at.isoformat() if resp.pinned_at else None,
        "pinned_by_id": str(resp.pinned_by_id) if resp.pinned_by_id else None,
        "pinned_by_name": resp.pinned_by_name,
    }


async def _assert_room_access(
    room_id: uuid.UUID, user: User, db: AsyncSession
) -> ChatRoom:
    room = (
        await db.execute(select(ChatRoom).where(ChatRoom.id == room_id))
    ).scalar_one_or_none()
    if not room:
        raise HTTPException(status_code=404, detail="Chat room not found")

    if user.role != UserRole.SUPER_ADMIN and room.tenant_id != user.tenant_id:
        raise HTTPException(status_code=403, detail="Access denied to this chat room")

    if room.room_type == RoomType.BOARD and user.role not in BOARD_ROLES:
        raise HTTPException(status_code=403, detail="Board room access is restricted to officers")

    if room.room_type == RoomType.DIRECT:
        participant = (
            await db.execute(
                select(ChatParticipant.id).where(
                    ChatParticipant.room_id == room.id,
                    ChatParticipant.user_id == user.id,
                )
            )
        ).scalar_one_or_none()
        if not participant:
            raise HTTPException(status_code=403, detail="You are not a participant of this chat")

    return room


async def _resolve_reply_quote(
    reply_to_id: Optional[uuid.UUID],
    room_id: uuid.UUID,
    db: AsyncSession,
) -> Tuple[Optional[uuid.UUID], Optional[str]]:
    if not reply_to_id:
        return None, None
    parent = (
        await db.execute(
            select(ChatMessage).where(
                ChatMessage.id == reply_to_id,
                ChatMessage.room_id == room_id,
            )
        )
    ).scalar_one_or_none()
    if not parent:
        return None, None
    if getattr(parent, "is_deleted", False):
        return parent.id, "This message was deleted"
    preview = _build_last_message_preview(parent) or ""
    return parent.id, preview[:140]


async def _get_room_recipient_ids(
    room: ChatRoom, sender_id: uuid.UUID, db: AsyncSession
) -> List[uuid.UUID]:
    if room.room_type == RoomType.DIRECT:
        p_ids = (
            await db.execute(
                select(ChatParticipant.user_id).where(
                    ChatParticipant.room_id == room.id,
                    ChatParticipant.user_id != sender_id,
                )
            )
        ).scalars().all()
        return list(p_ids)

    if not room.tenant_id:
        return []

    if room.room_type == RoomType.BOARD:
        q = select(User.id).where(
            User.tenant_id == room.tenant_id,
            User.id != sender_id,
            User.role.in_(BOARD_ROLES),
            User.is_active == True,
        )
    else:
        q = select(User.id).where(
            User.tenant_id == room.tenant_id,
            User.id != sender_id,
            User.is_active == True,
        )
    return list((await db.execute(q)).scalars().all())


async def _upsert_read_receipt(
    room_id: uuid.UUID, user_id: uuid.UUID, db: AsyncSession
) -> datetime:
    now = datetime.utcnow().replace(tzinfo=None)
    receipts = (
        await db.execute(
            select(ChatReadReceipt)
            .where(
                ChatReadReceipt.room_id == room_id,
                ChatReadReceipt.user_id == user_id,
            )
            .order_by(desc(ChatReadReceipt.last_read_at))
        )
    ).scalars().all()

    if receipts:
        receipts[0].last_read_at = now
        for duplicate in receipts[1:]:
            await db.delete(duplicate)
    else:
        db.add(ChatReadReceipt(room_id=room_id, user_id=user_id, last_read_at=now))

    await db.commit()
    return now


async def ensure_club_default_rooms(tenant_id: uuid.UUID, db: AsyncSession):
    general_room = (
        await db.execute(
            select(ChatRoom).where(
                ChatRoom.tenant_id == tenant_id,
                ChatRoom.room_type == RoomType.GENERAL,
            )
        )
    ).scalar_one_or_none()

    if not general_room:
        db.add(
            ChatRoom(
                tenant_id=tenant_id,
                name="General Club Chat",
                room_type=RoomType.GENERAL,
            )
        )

    board_room = (
        await db.execute(
            select(ChatRoom).where(
                ChatRoom.tenant_id == tenant_id,
                ChatRoom.room_type == RoomType.BOARD,
            )
        )
    ).scalar_one_or_none()

    if not board_room:
        db.add(
            ChatRoom(
                tenant_id=tenant_id,
                name="Board Members Only",
                room_type=RoomType.BOARD,
            )
        )

    await db.commit()


@router.get("/online-users")
async def get_online_club_users(
    current_user: User = Depends(get_current_user),
):
    if not current_user.tenant_id:
        return {"online_user_ids": []}
    return {"online_user_ids": manager.get_online_user_ids(str(current_user.tenant_id))}


@router.get("/rooms", response_model=List[ChatRoomResponse])
async def get_user_chat_rooms(
    current_user: User = Depends(get_current_user),
    db: AsyncSession = Depends(get_db),
):
    if not current_user.tenant_id:
        return []

    await ensure_club_default_rooms(current_user.tenant_id, db)

    allowed_types = [RoomType.GENERAL]
    if current_user.role in BOARD_ROLES:
        allowed_types.append(RoomType.BOARD)

    rooms_query = select(ChatRoom).where(
        ChatRoom.tenant_id == current_user.tenant_id,
        ChatRoom.room_type.in_(allowed_types),
    )
    public_rooms = list((await db.execute(rooms_query)).scalars().all())

    direct_query = (
        select(ChatRoom)
        .join(ChatParticipant, ChatRoom.id == ChatParticipant.room_id)
        .where(
            ChatRoom.tenant_id == current_user.tenant_id,
            ChatRoom.room_type == RoomType.DIRECT,
            ChatParticipant.user_id == current_user.id,
        )
    )
    direct_rooms = list((await db.execute(direct_query)).scalars().all())

    all_rooms = public_rooms + direct_rooms
    tenant_key = str(current_user.tenant_id)
    response_list: List[ChatRoomResponse] = []

    for r in all_rooms:
        display_name = r.name
        other_user_id: Optional[uuid.UUID] = None
        is_online = False

        if r.room_type == RoomType.DIRECT:
            other_p = (
                await db.execute(
                    select(User)
                    .join(ChatParticipant, User.id == ChatParticipant.user_id)
                    .where(ChatParticipant.room_id == r.id, User.id != current_user.id)
                )
            ).scalar_one_or_none()
            if other_p:
                display_name = other_p.full_name
                other_user_id = other_p.id
                is_online = manager.is_user_online(tenant_key, str(other_p.id))
            else:
                display_name = "Direct Chat"

        last_msg = (
            await db.execute(
                select(ChatMessage)
                .where(ChatMessage.room_id == r.id)
                .order_by(desc(ChatMessage.created_at))
                .limit(1)
            )
        ).scalar_one_or_none()

        read_receipt = (
            await db.execute(
                select(ChatReadReceipt)
                .where(
                    ChatReadReceipt.room_id == r.id,
                    ChatReadReceipt.user_id == current_user.id,
                )
                .order_by(desc(ChatReadReceipt.last_read_at))
            )
        ).scalars().first()

        unread_filter = [ChatMessage.room_id == r.id, ChatMessage.sender_id != current_user.id]
        if read_receipt:
            unread_filter.append(ChatMessage.created_at > read_receipt.last_read_at)

        unread_count = (
            await db.execute(select(func.count(ChatMessage.id)).where(and_(*unread_filter)))
        ).scalar_one()

        pinned_count = (
            await db.execute(
                select(func.count(ChatMessage.id)).where(
                    ChatMessage.room_id == r.id,
                    ChatMessage.is_pinned == True,
                    or_not_deleted := (ChatMessage.is_deleted.is_(False) | ChatMessage.is_deleted.is_(None)),
                )
            )
        ).scalar_one()

        response_list.append(
            ChatRoomResponse(
                id=r.id,
                name=display_name or "Chat Room",
                room_type=r.room_type,
                other_user_id=other_user_id,
                is_online=is_online,
                pinned_count=pinned_count,
                last_message=_build_last_message_preview(last_msg),
                last_message_time=last_msg.created_at if last_msg else None,
                unread_count=unread_count,
            )
        )

    # Keep General first, Board second, then Direct sorted by latest activity
    def _sort_key(room_item: ChatRoomResponse):
        if room_item.room_type == RoomType.GENERAL:
            return (0, 0.0)
        if room_item.room_type == RoomType.BOARD:
            return (1, 0.0)
        ts = room_item.last_message_time.timestamp() if room_item.last_message_time else 0.0
        return (2, -ts)

    response_list.sort(key=_sort_key)
    return response_list


@router.get("/rooms/{room_id}/read-receipts", response_model=List[RoomReadReceiptItem])
async def get_room_read_receipts(
    room_id: uuid.UUID,
    current_user: User = Depends(get_current_user),
    db: AsyncSession = Depends(get_db),
):
    await _assert_room_access(room_id, current_user, db)
    rows = (
        await db.execute(
            select(ChatReadReceipt, User.full_name)
            .join(User, ChatReadReceipt.user_id == User.id)
            .where(ChatReadReceipt.room_id == room_id)
            .order_by(desc(ChatReadReceipt.last_read_at))
        )
    ).all()

    seen: set = set()
    items: List[RoomReadReceiptItem] = []
    for receipt, full_name in rows:
        uid = str(receipt.user_id).lower()
        if uid in seen:
            continue
        seen.add(uid)
        items.append(
            RoomReadReceiptItem(
                user_id=receipt.user_id,
                full_name=full_name or "Member",
                last_read_at=receipt.last_read_at,
            )
        )
    return items


@router.post("/rooms/{room_id}/read")
async def mark_room_as_read(
    room_id: uuid.UUID,
    current_user: User = Depends(get_current_user),
    db: AsyncSession = Depends(get_db),
):
    await _assert_room_access(room_id, current_user, db)
    now = await _upsert_read_receipt(room_id, current_user.id, db)

    await manager.broadcast_to_room(
        str(room_id),
        {
            "type": "CHAT_READ_RECEIPT",
            "room_id": str(room_id),
            "user_id": str(current_user.id),
            "full_name": current_user.full_name,
            "last_read_at": now.isoformat(),
        },
    )
    return {"status": "success", "room_id": str(room_id), "last_read_at": now.isoformat()}


@router.get("/rooms/{room_id}/messages", response_model=List[MessageResponse])
async def get_room_messages(
    room_id: uuid.UUID,
    limit: int = 100,
    current_user: User = Depends(get_current_user),
    db: AsyncSession = Depends(get_db),
):
    await _assert_room_access(room_id, current_user, db)
    PinnedByUser = aliased(User)
    query = (
        select(ChatMessage, User.full_name, User.role, PinnedByUser.full_name)
        .outerjoin(User, ChatMessage.sender_id == User.id)
        .outerjoin(PinnedByUser, ChatMessage.pinned_by_id == PinnedByUser.id)
        .where(ChatMessage.room_id == room_id)
        .order_by(desc(ChatMessage.created_at))
        .limit(limit)
    )
    result = await db.execute(query)
    messages = list(reversed(result.all()))

    return [
        _format_message_response(
            msg,
            name or "Unknown",
            role.value if role and hasattr(role, "value") else str(role or "MEMBER"),
            pinned_by_name=pinned_by_name,
        )
        for msg, name, role, pinned_by_name in messages
    ]


@router.get("/rooms/{room_id}/pinned", response_model=List[MessageResponse])
async def get_room_pinned_messages(
    room_id: uuid.UUID,
    current_user: User = Depends(get_current_user),
    db: AsyncSession = Depends(get_db),
):
    await _assert_room_access(room_id, current_user, db)
    PinnedByUser = aliased(User)
    query = (
        select(ChatMessage, User.full_name, User.role, PinnedByUser.full_name)
        .outerjoin(User, ChatMessage.sender_id == User.id)
        .outerjoin(PinnedByUser, ChatMessage.pinned_by_id == PinnedByUser.id)
        .where(
            ChatMessage.room_id == room_id,
            ChatMessage.is_pinned == True,
            (ChatMessage.is_deleted.is_(False) | ChatMessage.is_deleted.is_(None)),
        )
        .order_by(desc(ChatMessage.pinned_at))
    )
    rows = (await db.execute(query)).all()
    return [
        _format_message_response(
            msg,
            name or "Unknown",
            role.value if role and hasattr(role, "value") else str(role or "MEMBER"),
            pinned_by_name=pinned_by_name,
        )
        for msg, name, role, pinned_by_name in rows
    ]


@router.post("/rooms/{room_id}/messages", response_model=MessageResponse)
async def send_room_message(
    room_id: uuid.UUID,
    req: SendMessageRequest,
    background_tasks: BackgroundTasks,
    current_user: User = Depends(get_current_user),
    db: AsyncSession = Depends(get_db),
):
    room = await _assert_room_access(room_id, current_user, db)
    content = req.content.strip()
    if not content:
        raise HTTPException(status_code=400, detail="Message content cannot be empty")

    reply_id, reply_snippet = await _resolve_reply_quote(req.reply_to_id, room_id, db)

    now = datetime.utcnow().replace(tzinfo=None)
    msg = ChatMessage(
        room_id=room_id,
        sender_id=current_user.id,
        content=content,
        created_at=now,
        is_edited=False,
        is_deleted=False,
        reactions={},
        reply_to_id=reply_id,
        reply_snippet=reply_snippet,
        is_pinned=False,
    )
    db.add(msg)
    await db.commit()
    await db.refresh(msg)

    user_role_str = current_user.role.value if hasattr(current_user.role, "value") else str(current_user.role)
    payload = _serialize_message_ws_payload(msg, current_user.full_name, user_role_str)

    await manager.broadcast_to_room(str(room_id), payload)
    if current_user.tenant_id:
        await manager.broadcast_to_tenant(str(current_user.tenant_id), payload)

    target_ids = await _get_room_recipient_ids(room, current_user.id, db)
    if target_ids:
        background_tasks.add_task(
            dispatch_push_to_users,
            user_ids=target_ids,
            title=f"💬 {current_user.full_name}",
            body=content[:100],
            url="/chat",
            tag=f"chat-{str(room_id)}",
        )

    return _format_message_response(msg, current_user.full_name, user_role_str)


@router.post("/rooms/{room_id}/attachments", response_model=MessageResponse)
async def upload_chat_attachment(
    room_id: uuid.UUID,
    background_tasks: BackgroundTasks,
    file: UploadFile = File(...),
    content: Optional[str] = Form(""),
    reply_to_id: Optional[str] = Form(None),
    current_user: User = Depends(get_current_user),
    db: AsyncSession = Depends(get_db),
):
    room = await _assert_room_access(room_id, current_user, db)

    original_filename = file.filename or "attachment"
    att_type, _ = _classify_attachment(original_filename, file.content_type)

    file_bytes = await file.read()
    file_size = len(file_bytes)
    if file_size == 0:
        raise HTTPException(status_code=400, detail="Uploaded file is empty")
    if file_size > MAX_ATTACHMENT_BYTES:
        raise HTTPException(status_code=400, detail="File size exceeds 15 MB limit")

    await file.seek(0)
    tenant_folder = str(room.tenant_id or current_user.tenant_id or "shared").lower()

    try:
        upload_result = await asyncio.to_thread(
            cloudinary.uploader.upload,
            file.file,
            folder=f"chatup_chat/{tenant_folder}",
            resource_type="auto",
            access_mode="public",
            use_filename=True,
            unique_filename=True,
        )
        secure_url = upload_result.get("secure_url")
        if not secure_url:
            raise Exception("Cloudinary secure URL not received")
    except Exception as e:
        logger.error("Chat attachment upload failed: %s", str(e))
        raise HTTPException(status_code=500, detail="Failed to upload attachment to cloud storage")

    parsed_reply_uuid: Optional[uuid.UUID] = None
    if reply_to_id:
        try:
            parsed_reply_uuid = uuid.UUID(reply_to_id)
        except ValueError:
            parsed_reply_uuid = None

    resolved_reply_id, reply_snippet = await _resolve_reply_quote(parsed_reply_uuid, room_id, db)

    caption = (content or "").strip()
    now = datetime.utcnow().replace(tzinfo=None)
    msg = ChatMessage(
        room_id=room_id,
        sender_id=current_user.id,
        content=caption,
        created_at=now,
        is_edited=False,
        is_deleted=False,
        reactions={},
        reply_to_id=resolved_reply_id,
        reply_snippet=reply_snippet,
        attachment_url=secure_url,
        attachment_name=original_filename[:255],
        attachment_type=att_type,
        attachment_size=file_size,
        is_pinned=False,
    )
    db.add(msg)
    await db.commit()
    await db.refresh(msg)

    user_role_str = current_user.role.value if hasattr(current_user.role, "value") else str(current_user.role)
    payload = _serialize_message_ws_payload(msg, current_user.full_name, user_role_str)

    await manager.broadcast_to_room(str(room_id), payload)
    if current_user.tenant_id:
        await manager.broadcast_to_tenant(str(current_user.tenant_id), payload)

    target_ids = await _get_room_recipient_ids(room, current_user.id, db)
    if target_ids:
        push_body = caption[:100] if caption else (
            f"Photo: {original_filename}" if att_type == "image" else f"File: {original_filename}"
        )
        background_tasks.add_task(
            dispatch_push_to_users,
            user_ids=target_ids,
            title=f"💬 {current_user.full_name}",
            body=push_body,
            url="/chat",
            tag=f"chat-{str(room_id)}",
        )

    return _format_message_response(msg, current_user.full_name, user_role_str)


@router.put("/messages/{message_id}", response_model=MessageResponse)
async def edit_room_message(
    message_id: uuid.UUID,
    req: EditMessageRequest,
    current_user: User = Depends(get_current_user),
    db: AsyncSession = Depends(get_db),
):
    """Allows sender to edit their message."""
    new_text = req.content.strip()
    if not new_text:
        raise HTTPException(status_code=400, detail="Edited content cannot be empty")

    msg = (await db.execute(select(ChatMessage).where(ChatMessage.id == message_id))).scalar_one_or_none()
    if not msg:
        raise HTTPException(status_code=404, detail="Message not found")

    await _assert_room_access(msg.room_id, current_user, db)

    if msg.sender_id != current_user.id and current_user.role != UserRole.SUPER_ADMIN:
        raise HTTPException(status_code=403, detail="You can only edit your own messages")

    if getattr(msg, "is_deleted", False):
        raise HTTPException(status_code=400, detail="Cannot edit a deleted message")

    now = datetime.utcnow().replace(tzinfo=None)
    msg.content = new_text
    msg.is_edited = True
    msg.edited_at = now

    await db.commit()
    await db.refresh(msg)

    sender_name = (
        await db.execute(select(User.full_name).where(User.id == msg.sender_id))
    ).scalar_one_or_none() or "Member"
    user_role_str = current_user.role.value if hasattr(current_user.role, "value") else str(current_user.role)

    payload = {
        "type": "CHAT_MESSAGE_EDITED",
        "id": str(msg.id),
        "room_id": str(msg.room_id),
        "content": msg.content,
        "is_edited": True,
        "edited_at": now.isoformat(),
    }
    await manager.broadcast_to_room(str(msg.room_id), payload)

    return _format_message_response(msg, sender_name, user_role_str)


@router.delete("/messages/{message_id}")
async def delete_room_message(
    message_id: uuid.UUID,
    current_user: User = Depends(get_current_user),
    db: AsyncSession = Depends(get_db),
):
    """Allows sender or Club President/Admin to delete a message (soft delete)."""
    msg = (await db.execute(select(ChatMessage).where(ChatMessage.id == message_id))).scalar_one_or_none()
    if not msg:
        raise HTTPException(status_code=404, detail="Message not found")

    await _assert_room_access(msg.room_id, current_user, db)

    is_author = msg.sender_id == current_user.id
    is_moderator = current_user.role in ADMIN_MODERATOR_ROLES
    if not is_author and not is_moderator:
        raise HTTPException(status_code=403, detail="Permission denied to delete this message")

    msg.is_deleted = True
    msg.content = "This message was deleted"
    msg.reactions = {}
    msg.reply_to_id = None
    msg.reply_snippet = None
    msg.attachment_url = None
    msg.attachment_name = None
    msg.attachment_type = None
    msg.attachment_size = None
    msg.is_pinned = False
    msg.pinned_at = None
    msg.pinned_by_id = None
    flag_modified(msg, "reactions")

    await db.commit()

    payload = {
        "type": "CHAT_MESSAGE_DELETED",
        "id": str(msg.id),
        "room_id": str(msg.room_id),
        "deleted_by_id": str(current_user.id),
    }
    await manager.broadcast_to_room(str(msg.room_id), payload)

    return {"status": "success", "id": str(message_id)}


@router.post("/messages/{message_id}/react", response_model=MessageResponse)
async def react_to_room_message(
    message_id: uuid.UUID,
    req: ReactMessageRequest,
    current_user: User = Depends(get_current_user),
    db: AsyncSession = Depends(get_db),
):
    """Toggles an emoji reaction on a message."""
    emoji = req.emoji.strip()
    if not emoji:
        raise HTTPException(status_code=400, detail="Emoji cannot be empty")

    msg = (await db.execute(select(ChatMessage).where(ChatMessage.id == message_id))).scalar_one_or_none()
    if not msg:
        raise HTTPException(status_code=404, detail="Message not found")

    await _assert_room_access(msg.room_id, current_user, db)

    if getattr(msg, "is_deleted", False):
        raise HTTPException(status_code=400, detail="Cannot react to a deleted message")

    current_reactions: Dict[str, List[str]] = dict(getattr(msg, "reactions", {}) or {})
    my_uid = str(current_user.id).lower()

    user_list = list(current_reactions.get(emoji, []))
    if my_uid in user_list:
        user_list.remove(my_uid)
        if user_list:
            current_reactions[emoji] = user_list
        else:
            current_reactions.pop(emoji, None)
    else:
        user_list.append(my_uid)
        current_reactions[emoji] = user_list

    msg.reactions = current_reactions
    flag_modified(msg, "reactions")
    await db.commit()
    await db.refresh(msg)

    payload = {
        "type": "CHAT_MESSAGE_REACTED",
        "id": str(msg.id),
        "room_id": str(msg.room_id),
        "reactions": msg.reactions,
    }
    await manager.broadcast_to_room(str(msg.room_id), payload)

    sender_name = (
        await db.execute(select(User.full_name).where(User.id == msg.sender_id))
    ).scalar_one_or_none() or "Member"
    user_role_str = current_user.role.value if hasattr(current_user.role, "value") else str(current_user.role)

    return _format_message_response(msg, sender_name, user_role_str)


@router.post("/messages/{message_id}/pin", response_model=MessageResponse)
async def pin_or_unpin_message(
    message_id: uuid.UUID,
    req: PinMessageRequest,
    current_user: User = Depends(get_current_user),
    db: AsyncSession = Depends(get_db),
):
    """Pins or unpins a message. Group/Board rooms require officer role; Direct chats allow both participants."""
    msg = (await db.execute(select(ChatMessage).where(ChatMessage.id == message_id))).scalar_one_or_none()
    if not msg:
        raise HTTPException(status_code=404, detail="Message not found")

    room = await _assert_room_access(msg.room_id, current_user, db)

    if getattr(msg, "is_deleted", False):
        raise HTTPException(status_code=400, detail="Cannot pin a deleted message")

    if room.room_type != RoomType.DIRECT and current_user.role not in BOARD_ROLES:
        raise HTTPException(status_code=403, detail="Only club officers can pin messages in group chats")

    now = datetime.utcnow().replace(tzinfo=None)
    if req.pinned:
        msg.is_pinned = True
        msg.pinned_at = now
        msg.pinned_by_id = current_user.id
        pinned_by_name: Optional[str] = current_user.full_name
    else:
        msg.is_pinned = False
        msg.pinned_at = None
        msg.pinned_by_id = None
        pinned_by_name = None

    await db.commit()
    await db.refresh(msg)

    sender_row = (
        await db.execute(select(User.full_name, User.role).where(User.id == msg.sender_id))
    ).first()
    sender_name = sender_row[0] if sender_row else "Member"
    sender_role = (
        sender_row[1].value
        if sender_row and sender_row[1] and hasattr(sender_row[1], "value")
        else str(sender_row[1] if sender_row else "MEMBER")
    )

    payload = _serialize_message_ws_payload(
        msg,
        sender_name,
        sender_role,
        pinned_by_name=pinned_by_name,
        event_type="CHAT_MESSAGE_PINNED",
    )
    await manager.broadcast_to_room(str(msg.room_id), payload)

    return _format_message_response(msg, sender_name, sender_role, pinned_by_name=pinned_by_name)


@router.post("/direct", response_model=ChatRoomResponse)
async def get_or_create_direct_chat(
    req: CreateDirectChatRequest,
    current_user: User = Depends(get_current_user),
    db: AsyncSession = Depends(get_db),
):
    if req.target_user_id == current_user.id:
        raise HTTPException(status_code=400, detail="Cannot chat with yourself")

    target_user = (
        await db.execute(select(User).where(User.id == req.target_user_id))
    ).scalar_one_or_none()
    if not target_user:
        raise HTTPException(status_code=404, detail="Target user not found")

    if current_user.role != UserRole.SUPER_ADMIN and target_user.tenant_id != current_user.tenant_id:
        raise HTTPException(status_code=403, detail="Cannot start a direct chat outside your club")

    my_direct_rooms = (
        await db.execute(
            select(ChatParticipant.room_id)
            .join(ChatRoom, ChatParticipant.room_id == ChatRoom.id)
            .where(
                ChatParticipant.user_id == current_user.id,
                ChatRoom.room_type == RoomType.DIRECT,
            )
        )
    ).scalars().all()

    target_direct_rooms = (
        await db.execute(
            select(ChatParticipant.room_id)
            .join(ChatRoom, ChatParticipant.room_id == ChatRoom.id)
            .where(
                ChatParticipant.user_id == target_user.id,
                ChatRoom.room_type == RoomType.DIRECT,
            )
        )
    ).scalars().all()

    common_rooms = set(my_direct_rooms).intersection(set(target_direct_rooms))
    tenant_key = str(current_user.tenant_id or "")
    target_online = manager.is_user_online(tenant_key, str(target_user.id)) if tenant_key else False

    if common_rooms:
        room_id = list(common_rooms)[0]
        return ChatRoomResponse(
            id=room_id,
            name=target_user.full_name,
            room_type=RoomType.DIRECT,
            other_user_id=target_user.id,
            is_online=target_online,
            unread_count=0,
        )

    new_room = ChatRoom(tenant_id=current_user.tenant_id, room_type=RoomType.DIRECT)
    db.add(new_room)
    await db.flush()

    db.add(ChatParticipant(room_id=new_room.id, user_id=current_user.id))
    db.add(ChatParticipant(room_id=new_room.id, user_id=target_user.id))
    await db.commit()

    return ChatRoomResponse(
        id=new_room.id,
        name=target_user.full_name,
        room_type=RoomType.DIRECT,
        other_user_id=target_user.id,
        is_online=target_online,
        unread_count=0,
    )


# ================= LIVE ROOM WEBSOCKET ENDPOINT =================
@router.websocket("/ws/{room_id}")
async def chat_websocket_endpoint(
    websocket: WebSocket,
    room_id: str,
    token: str = Query(...),
):
    try:
        payload_data = jwt.decode(token, SECRET_KEY, algorithms=[ALGORITHM])
        user_id = uuid.UUID(payload_data.get("sub"))
        room_uuid = uuid.UUID(room_id)
    except Exception:
        await websocket.close(code=1008)
        return

    async with AsyncSessionLocal() as db:
        user = (await db.execute(select(User).where(User.id == user_id))).scalar_one_or_none()
        if not user:
            await websocket.close(code=1008)
            return
        try:
            await _assert_room_access(room_uuid, user, db)
        except HTTPException:
            await websocket.close(code=1008)
            return

    await manager.connect_room(room_id, websocket)

    try:
        while True:
            data = await websocket.receive_json()
            msg_type = data.get("type")

            # Keep-alive heartbeat
            if msg_type == "ping":
                await websocket.send_json({"type": "pong"})
                continue

            # Ephemeral Typing Indicator (zero DB writes)
            if msg_type == "typing":
                await manager.broadcast_to_room_except(
                    room_id,
                    {
                        "type": "CHAT_TYPING",
                        "room_id": room_id,
                        "user_id": str(user.id),
                        "user_name": user.full_name,
                        "is_typing": bool(data.get("is_typing", False)),
                    },
                    exclude_ws=websocket,
                )
                continue

            # Live Read Receipt Sync
            if msg_type == "mark-read":
                async with AsyncSessionLocal() as db:
                    now = await _upsert_read_receipt(room_uuid, user.id, db)
                await manager.broadcast_to_room(
                    room_id,
                    {
                        "type": "CHAT_READ_RECEIPT",
                        "room_id": room_id,
                        "user_id": str(user.id),
                        "full_name": user.full_name,
                        "last_read_at": now.isoformat(),
                    },
                )
                continue

            # Normal New Message
            if not msg_type or msg_type == "chat-message":
                content = (data.get("content") or "").strip()
                if not content:
                    continue

                raw_reply_id = data.get("reply_to_id")
                parsed_reply_uuid: Optional[uuid.UUID] = None
                if raw_reply_id:
                    try:
                        parsed_reply_uuid = uuid.UUID(str(raw_reply_id))
                    except ValueError:
                        parsed_reply_uuid = None

                async with AsyncSessionLocal() as db:
                    room_obj = (
                        await db.execute(select(ChatRoom).where(ChatRoom.id == room_uuid))
                    ).scalar_one_or_none()
                    if not room_obj:
                        continue

                    reply_id, reply_snippet = await _resolve_reply_quote(parsed_reply_uuid, room_uuid, db)

                    now = datetime.utcnow().replace(tzinfo=None)
                    msg = ChatMessage(
                        room_id=room_uuid,
                        sender_id=user.id,
                        content=content,
                        created_at=now,
                        is_edited=False,
                        is_deleted=False,
                        reactions={},
                        reply_to_id=reply_id,
                        reply_snippet=reply_snippet,
                        is_pinned=False,
                    )
                    db.add(msg)
                    await db.commit()
                    await db.refresh(msg)

                    user_role_str = user.role.value if hasattr(user.role, "value") else str(user.role)
                    payload = _serialize_message_ws_payload(msg, user.full_name, user_role_str)
                    sub_users = await _get_room_recipient_ids(room_obj, user.id, db)

                await manager.broadcast_to_room(room_id, payload)
                if user.tenant_id:
                    await manager.broadcast_to_tenant(str(user.tenant_id), payload)

                if sub_users:
                    asyncio.create_task(
                        dispatch_push_to_users(
                            user_ids=sub_users,
                            title=f"💬 {user.full_name}",
                            body=content[:100],
                            url="/chat",
                            tag=f"chat-{room_id}",
                        )
                    )

    except WebSocketDisconnect:
        manager.disconnect_room(room_id, websocket)
        await manager.broadcast_to_room(
            room_id,
            {
                "type": "CHAT_TYPING",
                "room_id": room_id,
                "user_id": str(user.id),
                "user_name": user.full_name,
                "is_typing": False,
            },
        )


# ================= GLOBAL REAL-TIME SYNC WEBSOCKET =================
@router.websocket("/ws/global/sync")
async def global_realtime_sync_endpoint(
    websocket: WebSocket,
    token: str = Query(...),
):
    try:
        payload_data = jwt.decode(token, SECRET_KEY, algorithms=[ALGORITHM])
        user_id = uuid.UUID(payload_data.get("sub"))
    except Exception:
        await websocket.close(code=1008)
        return

    async with AsyncSessionLocal() as db:
        user = (await db.execute(select(User).where(User.id == user_id))).scalar_one_or_none()
        if not user:
            await websocket.close(code=1008)
            return

        if user.tenant_id:
            tenant_id_str = str(user.tenant_id).lower()
            is_club_user = True
        elif user.role == UserRole.SUPER_ADMIN:
            tenant_id_str = "platform_admin_channel"
            is_club_user = False
        elif user.role == UserRole.DISTRICT_GOVERNOR:
            safe_district = str(user.district).replace(" ", "_").lower() if user.district else "unknown"
            tenant_id_str = f"district_{safe_district}"
            is_club_user = False
        else:
            await websocket.close(code=1008)
            return

    await manager.connect_tenant(tenant_id_str, websocket)
    user_id_str = str(user.id).lower()

    if is_club_user:
        became_online = manager.mark_user_online(tenant_id_str, user_id_str)
        if became_online:
            await manager.broadcast_to_tenant(
                tenant_id_str,
                {
                    "type": "USER_PRESENCE",
                    "user_id": user_id_str,
                    "is_online": True,
                    "online_user_ids": manager.get_online_user_ids(tenant_id_str),
                },
            )

    try:
        while True:
            await websocket.receive_text()
    except WebSocketDisconnect:
        pass
    finally:
        manager.disconnect_tenant(tenant_id_str, websocket)
        if is_club_user:
            became_offline = manager.mark_user_offline(tenant_id_str, user_id_str)
            if became_offline:
                await manager.broadcast_to_tenant(
                    tenant_id_str,
                    {
                        "type": "USER_PRESENCE",
                        "user_id": user_id_str,
                        "is_online": False,
                        "online_user_ids": manager.get_online_user_ids(tenant_id_str),
                    },
                )