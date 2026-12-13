# chatup/backend/app/api/v1/chat.py
import uuid
import asyncio
from datetime import datetime
from typing import List, Dict
from fastapi import (
    APIRouter,
    Depends,
    HTTPException,
    WebSocket,
    WebSocketDisconnect,
    Query,
    BackgroundTasks,
)
from sqlalchemy.ext.asyncio import AsyncSession
from sqlalchemy import select, and_, or_, desc, func
from sqlalchemy.orm.attributes import flag_modified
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
    CreateDirectChatRequest,
    SendMessageRequest,
    EditMessageRequest,
    ReactMessageRequest,
)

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


def _format_message_response(msg: ChatMessage, name: str, role: str) -> MessageResponse:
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
        reactions=clean_reactions,
    )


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
    response_list = []

    for r in all_rooms:
        display_name = r.name
        if r.room_type == RoomType.DIRECT:
            other_p = (
                await db.execute(
                    select(User)
                    .join(ChatParticipant, User.id == ChatParticipant.user_id)
                    .where(ChatParticipant.room_id == r.id, User.id != current_user.id)
                )
            ).scalar_one_or_none()
            display_name = other_p.full_name if other_p else "Direct Chat"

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

        last_content = None
        if last_msg:
            last_content = "This message was deleted" if getattr(last_msg, "is_deleted", False) else last_msg.content

        response_list.append(
            ChatRoomResponse(
                id=r.id,
                name=display_name or "Chat Room",
                room_type=r.room_type,
                last_message=last_content,
                last_message_time=last_msg.created_at if last_msg else None,
                unread_count=unread_count,
            )
        )

    return response_list


@router.post("/rooms/{room_id}/read")
async def mark_room_as_read(
    room_id: uuid.UUID,
    current_user: User = Depends(get_current_user),
    db: AsyncSession = Depends(get_db),
):
    now = datetime.utcnow().replace(tzinfo=None)
    receipts = (
        await db.execute(
            select(ChatReadReceipt)
            .where(
                ChatReadReceipt.room_id == room_id,
                ChatReadReceipt.user_id == current_user.id,
            )
            .order_by(desc(ChatReadReceipt.last_read_at))
        )
    ).scalars().all()

    if receipts:
        receipts[0].last_read_at = now
        for duplicate in receipts[1:]:
            await db.delete(duplicate)
    else:
        db.add(ChatReadReceipt(room_id=room_id, user_id=current_user.id, last_read_at=now))

    await db.commit()
    return {"status": "success", "room_id": str(room_id)}


@router.get("/rooms/{room_id}/messages", response_model=List[MessageResponse])
async def get_room_messages(
    room_id: uuid.UUID,
    limit: int = 100,
    current_user: User = Depends(get_current_user),
    db: AsyncSession = Depends(get_db),
):
    query = (
        select(ChatMessage, User.full_name, User.role)
        .outerjoin(User, ChatMessage.sender_id == User.id)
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
        )
        for msg, name, role in messages
    ]


@router.post("/rooms/{room_id}/messages", response_model=MessageResponse)
async def send_room_message(
    room_id: uuid.UUID,
    req: SendMessageRequest,
    background_tasks: BackgroundTasks,
    current_user: User = Depends(get_current_user),
    db: AsyncSession = Depends(get_db),
):
    content = req.content.strip()
    if not content:
        raise HTTPException(status_code=400, detail="Message content cannot be empty")

    now = datetime.utcnow().replace(tzinfo=None)
    msg = ChatMessage(
        room_id=room_id,
        sender_id=current_user.id,
        content=content,
        created_at=now,
        is_edited=False,
        is_deleted=False,
        reactions={},
    )
    db.add(msg)
    await db.commit()
    await db.refresh(msg)

    user_role_str = current_user.role.value if hasattr(current_user.role, "value") else str(current_user.role)

    payload = {
        "type": "NEW_CHAT_MESSAGE",
        "id": str(msg.id),
        "room_id": str(msg.room_id),
        "sender_id": str(current_user.id),
        "sender_name": current_user.full_name,
        "sender_role": user_role_str,
        "content": msg.content,
        "created_at": msg.created_at.isoformat(),
        "is_edited": False,
        "edited_at": None,
        "is_deleted": False,
        "reactions": {},
    }

    # Broadcast via WebSockets
    await manager.broadcast_to_room(str(room_id), payload)
    if current_user.tenant_id:
        await manager.broadcast_to_tenant(str(current_user.tenant_id), payload)

    # Determine Web Push notification recipients
    target_ids: List[uuid.UUID] = []
    participant_ids = (
        await db.execute(
            select(ChatParticipant.user_id).where(
                ChatParticipant.room_id == room_id,
                ChatParticipant.user_id != current_user.id,
            )
        )
    ).scalars().all()

    if participant_ids:
        target_ids = list(participant_ids)
    else:
        room_obj = (
            await db.execute(select(ChatRoom).where(ChatRoom.id == room_id))
        ).scalar_one_or_none()
        if room_obj and room_obj.tenant_id:
            if room_obj.room_type == RoomType.BOARD:
                members_query = select(User.id).where(
                    User.tenant_id == room_obj.tenant_id,
                    User.id != current_user.id,
                    User.role.in_(BOARD_ROLES),
                    User.is_active == True,
                )
            else:
                members_query = select(User.id).where(
                    User.tenant_id == room_obj.tenant_id,
                    User.id != current_user.id,
                    User.is_active == True,
                )
            target_ids = list((await db.execute(members_query)).scalars().all())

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

    is_author = msg.sender_id == current_user.id
    is_moderator = current_user.role in ADMIN_MODERATOR_ROLES
    if not is_author and not is_moderator:
        raise HTTPException(status_code=403, detail="Permission denied to delete this message")

    msg.is_deleted = True
    msg.content = "This message was deleted"
    msg.reactions = {}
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

    if common_rooms:
        room_id = list(common_rooms)[0]
        return ChatRoomResponse(
            id=room_id,
            name=target_user.full_name,
            room_type=RoomType.DIRECT,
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
    except Exception:
        await websocket.close(code=1008)
        return

    async with AsyncSessionLocal() as db:
        user = (await db.execute(select(User).where(User.id == user_id))).scalar_one_or_none()
        if not user:
            await websocket.close(code=1008)
            return

    await manager.connect_room(room_id, websocket)

    try:
        while True:
            data = await websocket.receive_json()
            msg_type = data.get("type")

            # A. Normal New Message
            if not msg_type or msg_type == "chat-message":
                content = data.get("content", "").strip()
                if not content:
                    continue

                async with AsyncSessionLocal() as db:
                    now = datetime.utcnow().replace(tzinfo=None)
                    msg = ChatMessage(
                        room_id=uuid.UUID(room_id),
                        sender_id=user.id,
                        content=content,
                        created_at=now,
                        is_edited=False,
                        is_deleted=False,
                        reactions={},
                    )
                    db.add(msg)
                    await db.commit()
                    await db.refresh(msg)

                    payload = {
                        "type": "NEW_CHAT_MESSAGE",
                        "id": str(msg.id),
                        "room_id": str(msg.room_id),
                        "sender_id": str(user.id),
                        "sender_name": user.full_name,
                        "sender_role": user.role.value if hasattr(user.role, "value") else str(user.role),
                        "content": msg.content,
                        "created_at": msg.created_at.isoformat(),
                        "is_edited": False,
                        "edited_at": None,
                        "is_deleted": False,
                        "reactions": {},
                    }

                    p_query = select(ChatParticipant.user_id).where(
                        ChatParticipant.room_id == uuid.UUID(room_id),
                        ChatParticipant.user_id != user.id,
                    )
                    sub_users = list((await db.execute(p_query)).scalars().all())

                    if not sub_users:
                        room_obj = (
                            await db.execute(select(ChatRoom).where(ChatRoom.id == uuid.UUID(room_id)))
                        ).scalar_one_or_none()
                        if room_obj and room_obj.tenant_id:
                            if room_obj.room_type == RoomType.BOARD:
                                m_query = select(User.id).where(
                                    User.tenant_id == room_obj.tenant_id,
                                    User.id != user.id,
                                    User.role.in_(BOARD_ROLES),
                                    User.is_active == True,
                                )
                            else:
                                m_query = select(User.id).where(
                                    User.tenant_id == room_obj.tenant_id,
                                    User.id != user.id,
                                    User.is_active == True,
                                )
                            sub_users = list((await db.execute(m_query)).scalars().all())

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
        elif user.role == UserRole.SUPER_ADMIN:
            tenant_id_str = "platform_admin_channel"
        elif user.role == UserRole.DISTRICT_GOVERNOR:
            safe_district = str(user.district).replace(" ", "_").lower() if user.district else "unknown"
            tenant_id_str = f"district_{safe_district}"
        else:
            await websocket.close(code=1008)
            return

    await manager.connect_tenant(tenant_id_str, websocket)

    try:
        while True:
            await websocket.receive_text()
    except WebSocketDisconnect:
        manager.disconnect_tenant(tenant_id_str, websocket)