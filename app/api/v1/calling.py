# chatup/backend/app/api/v1/calling.py
import uuid
from typing import Dict, List, Optional, Set
from datetime import datetime
from pydantic import BaseModel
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
from sqlalchemy import select
import jwt

from app.core.database import get_db, AsyncSessionLocal
from app.core.deps import get_current_user
from app.core.security import SECRET_KEY, ALGORITHM
from app.core.ws_manager import manager
from app.core.push_service import dispatch_push_to_users
from app.models.user import User

router = APIRouter(prefix="/calling", tags=["Audio & Video Calling"])

call_rooms: Dict[str, Dict[WebSocket, dict]] = {}
call_room_meta: Dict[str, dict] = {}
active_call_sessions: Dict[str, dict] = {}

CALL_HOST_ROLES = [
    "SUPER_ADMIN",
    "DISTRICT_GOVERNOR",
    "PRESIDENT",
    "VICE_PRESIDENT",
    "SECRETARY",
    "VICE_SECRETARY",
    "PLANNER",
    "VICE_PLANNER",
    "TREASURER",
]


class InitiateCallRequest(BaseModel):
    room_id: str
    call_type: str = "video"
    target_user_id: Optional[uuid.UUID] = None
    target_user_ids: Optional[List[uuid.UUID]] = None
    meeting_title: Optional[str] = None


class DeclineCallRequest(BaseModel):
    room_id: str
    caller_id: Optional[uuid.UUID] = None


class EndCallRequest(BaseModel):
    room_id: str


class ActiveCallStatusResponse(BaseModel):
    is_active: bool
    room_id: Optional[str] = None
    caller_name: Optional[str] = None
    participant_count: int = 0
    call_type: str = "video"
    is_selected_group: bool = False
    meeting_title: Optional[str] = None


def _is_user_allowed_in_room(meta: dict, user_id_str: str) -> bool:
    allowed: Optional[Set[str]] = meta.get("allowed_user_ids")
    if allowed is None:
        return True
    return user_id_str.lower() in allowed


@router.get("/active", response_model=ActiveCallStatusResponse)
@router.get("/active-meeting", response_model=ActiveCallStatusResponse)
async def get_active_club_call(
    current_user: User = Depends(get_current_user),
):
    """Checks whether an active virtual conference or selected group call is ongoing for the current user."""
    if not current_user.tenant_id:
        return ActiveCallStatusResponse(is_active=False)

    tenant_id_str = str(current_user.tenant_id).lower()
    my_uid_str = str(current_user.id).lower()
    default_room_id = f"club-meeting-{tenant_id_str}"

    active_room = None
    participant_count = 0
    caller_name = None
    call_type = "video"
    is_selected_group = False
    meeting_title = None

    # 1. Inspect live WebSockets in tenant call rooms accessible to this user
    for r_key, conns in call_rooms.items():
        meta = call_room_meta.get(r_key, {})
        belongs_to_tenant = tenant_id_str in r_key or meta.get("tenant_id") == tenant_id_str
        if not belongs_to_tenant or len(conns) == 0:
            continue
        if not _is_user_allowed_in_room(meta, my_uid_str):
            continue

        active_room = r_key
        participant_count = len(conns)
        call_type = meta.get("call_type", "video")
        is_selected_group = bool(meta.get("is_selected_group", False))
        meeting_title = meta.get("meeting_title")

        for p in conns.values():
            if p.get("is_host"):
                caller_name = p.get("user_name")
                break
        if not caller_name and conns:
            caller_name = list(conns.values())[0].get("user_name")
        break

    # 2. Check ringing/initiated session window if peers haven't connected yet
    if not active_room:
        for r_key, sess in active_call_sessions.items():
            meta = call_room_meta.get(r_key, {})
            belongs_to_tenant = (
                r_key == default_room_id
                or tenant_id_str in r_key
                or meta.get("tenant_id") == tenant_id_str
            )
            if not belongs_to_tenant:
                continue
            if not _is_user_allowed_in_room(meta, my_uid_str):
                continue

            created_at = sess.get("created_at")
            if created_at and (datetime.utcnow().replace(tzinfo=None) - created_at).total_seconds() < 120:
                active_room = r_key
                caller_name = sess.get("caller_name")
                call_type = sess.get("call_type", "video")
                is_selected_group = bool(meta.get("is_selected_group", False))
                meeting_title = meta.get("meeting_title")
                break

    return ActiveCallStatusResponse(
        is_active=bool(active_room),
        room_id=active_room,
        caller_name=caller_name,
        participant_count=participant_count,
        call_type=call_type,
        is_selected_group=is_selected_group,
        meeting_title=meeting_title,
    )


@router.get("/room-status")
async def get_room_call_status(
    room_id: str,
    current_user: User = Depends(get_current_user),
):
    r_key = str(room_id).lower()
    is_active = False

    if r_key in call_rooms and len(call_rooms[r_key]) > 0:
        is_active = True
    elif r_key in active_call_sessions:
        created_at = active_call_sessions[r_key].get("created_at")
        if created_at and (datetime.utcnow().replace(tzinfo=None) - created_at).total_seconds() < 60:
            is_active = True

    meta = call_room_meta.get(r_key, {})
    return {
        "is_active": is_active,
        "room_id": room_id,
        "call_type": meta.get("call_type", "video"),
    }


@router.post("/initiate")
async def initiate_call(
    req: InitiateCallRequest,
    background_tasks: BackgroundTasks,
    current_user: User = Depends(get_current_user),
    db: AsyncSession = Depends(get_db),
):
    if not current_user.tenant_id:
        raise HTTPException(status_code=400, detail="User does not belong to a club")

    role_val = current_user.role.value if hasattr(current_user.role, "value") else str(current_user.role)
    selected_ids: List[uuid.UUID] = []
    if req.target_user_ids:
        seen_ids: Set[uuid.UUID] = set()
        for uid in req.target_user_ids:
            if uid != current_user.id and uid not in seen_ids:
                seen_ids.add(uid)
                selected_ids.append(uid)

    is_selected_group = len(selected_ids) > 0
    is_direct = bool(req.target_user_id and not is_selected_group)

    if not is_direct and not is_selected_group and role_val not in CALL_HOST_ROLES:
        raise HTTPException(
            status_code=403,
            detail="Only President or Club Officers can initiate club-wide conference meetings",
        )

    tenant_id_str = str(current_user.tenant_id).lower()
    r_key = str(req.room_id).lower()
    clean_call_type = req.call_type.lower()

    # Validate selected group members belong to the same tenant
    if is_selected_group:
        valid_members = (
            await db.execute(
                select(User.id).where(
                    User.tenant_id == current_user.tenant_id,
                    User.id.in_(selected_ids),
                    User.is_active == True,
                )
            )
        ).scalars().all()
        selected_ids = list(valid_members)
        if not selected_ids:
            raise HTTPException(status_code=400, detail="No valid active club members selected")

    target_user_name = None
    if is_direct and req.target_user_id:
        target_user = (
            await db.execute(
                select(User).where(
                    User.id == req.target_user_id,
                    User.tenant_id == current_user.tenant_id,
                )
            )
        ).scalar_one_or_none()
        if not target_user:
            raise HTTPException(status_code=404, detail="Target user not found in your club")
        target_user_name = target_user.full_name

    # Build or extend room metadata cleanly (supports ringing an absent member into an active room)
    if r_key not in call_room_meta:
        allowed_set: Optional[Set[str]] = None
        if is_direct and req.target_user_id:
            allowed_set = {str(current_user.id).lower(), str(req.target_user_id).lower()}
        elif is_selected_group:
            allowed_set = {str(current_user.id).lower(), *[str(uid).lower() for uid in selected_ids]}

        call_room_meta[r_key] = {
            "call_type": clean_call_type,
            "host_id": str(current_user.id),
            "tenant_id": tenant_id_str,
            "is_direct": is_direct,
            "is_selected_group": is_selected_group,
            "allowed_user_ids": allowed_set,
            "meeting_title": req.meeting_title,
        }
    else:
        clean_call_type = call_room_meta[r_key].get("call_type", clean_call_type)
        existing_allowed: Optional[Set[str]] = call_room_meta[r_key].get("allowed_user_ids")
        if existing_allowed is not None:
            if req.target_user_id:
                existing_allowed.add(str(req.target_user_id).lower())
            for uid in selected_ids:
                existing_allowed.add(str(uid).lower())

    active_call_sessions[r_key] = {
        "caller_id": current_user.id,
        "caller_name": current_user.full_name,
        "call_type": clean_call_type,
        "target_user_id": req.target_user_id if is_direct else None,
        "target_user_ids": selected_ids if is_selected_group else [],
        "answered_user_ids": set(),
        "created_at": datetime.utcnow().replace(tzinfo=None),
    }

    payload = {
        "type": "INCOMING_CALL",
        "room_id": req.room_id,
        "caller_id": str(current_user.id),
        "caller_name": current_user.full_name,
        "caller_role": role_val,
        "call_type": clean_call_type,
        "is_direct": is_direct,
        "is_selected_group": is_selected_group,
        "meeting_title": req.meeting_title or call_room_meta[r_key].get("meeting_title"),
        "target_user_id": str(req.target_user_id) if is_direct and req.target_user_id else None,
        "target_user_ids": [str(uid) for uid in selected_ids] if is_selected_group else None,
        "target_user_name": target_user_name,
    }

    # 1. Real-time WebSocket Broadcast
    await manager.broadcast_to_tenant(tenant_id_str, payload)

    # 2. Universal iOS / Android Web Push Dispatch
    call_url = f"/calling?room={req.room_id}&type={clean_call_type}&autoJoin=true"

    if is_direct and req.target_user_id:
        background_tasks.add_task(
            dispatch_push_to_users,
            user_ids=[req.target_user_id],
            title=f"📞 Incoming {clean_call_type.capitalize()} Call",
            body=f"{current_user.full_name} is calling you...",
            url=call_url,
            tag=f"call-{r_key}",
            badge_count=1,
            data={
                "type": "INCOMING_CALL",
                "room_id": req.room_id,
                "call_type": clean_call_type,
                "caller_name": current_user.full_name,
            },
        )
    elif is_selected_group:
        title_label = req.meeting_title or "Selected Group Meeting"
        background_tasks.add_task(
            dispatch_push_to_users,
            user_ids=selected_ids,
            title=f"👥 {title_label}",
            body=f"{current_user.full_name} invited you to a {clean_call_type} call. Tap to join.",
            url=call_url,
            tag=f"call-{r_key}",
            badge_count=1,
            data={
                "type": "INCOMING_CALL",
                "room_id": req.room_id,
                "call_type": clean_call_type,
                "caller_name": current_user.full_name,
            },
        )
    else:
        club_members = (
            await db.execute(
                select(User.id).where(
                    User.tenant_id == current_user.tenant_id,
                    User.id != current_user.id,
                    User.is_active == True,
                )
            )
        ).scalars().all()
        if club_members:
            background_tasks.add_task(
                dispatch_push_to_users,
                user_ids=list(club_members),
                title="🦁 Live Club Meeting",
                body=f"{current_user.full_name} started a {clean_call_type} meeting. Tap to join.",
                url=call_url,
                tag=f"call-{r_key}",
                badge_count=1,
                data={
                    "type": "INCOMING_CALL",
                    "room_id": req.room_id,
                    "call_type": clean_call_type,
                    "caller_name": current_user.full_name,
                },
            )

    return {
        "status": "ringing",
        "room_id": req.room_id,
        "call_type": clean_call_type,
        "invited_count": 1 if is_direct else len(selected_ids) if is_selected_group else None,
    }


@router.post("/decline")
async def decline_call(
    req: DeclineCallRequest,
    current_user: User = Depends(get_current_user),
):
    if current_user.tenant_id:
        await manager.broadcast_to_tenant(
            str(current_user.tenant_id).lower(),
            {
                "type": "CALL_DECLINED",
                "room_id": req.room_id,
                "declined_by_id": str(current_user.id),
                "declined_by_name": current_user.full_name,
            },
        )
    return {"status": "declined"}


@router.post("/end")
async def end_call(
    req: EndCallRequest,
    background_tasks: BackgroundTasks,
    current_user: User = Depends(get_current_user),
    db: AsyncSession = Depends(get_db),
):
    r_key = str(req.room_id).lower()

    if r_key in call_room_meta:
        del call_room_meta[r_key]

    if r_key in call_rooms:
        for conn in list(call_rooms[r_key].keys()):
            try:
                await conn.send_json({
                    "type": "meeting-ended-by-host",
                    "message": "The meeting was ended.",
                })
            except Exception:
                pass
        call_rooms[r_key].clear()
        del call_rooms[r_key]

    session = active_call_sessions.pop(r_key, None)
    if session and session.get("target_user_id"):
        target_uid = session["target_user_id"]
        answered_set = session.get("answered_user_ids", set())

        if str(target_uid).lower() not in answered_set:
            background_tasks.add_task(
                dispatch_push_to_users,
                user_ids=[target_uid],
                title="❌ Missed Call",
                body=f"You missed a {session['call_type']} call from {session['caller_name']}.",
                url="/calling",
                tag=f"call-{r_key}",
                badge_count=1,
                data={
                    "type": "MISSED_CALL",
                    "room_id": req.room_id,
                    "caller_id": str(session["caller_id"]),
                    "caller_name": session["caller_name"],
                },
            )

    if current_user.tenant_id:
        await manager.broadcast_to_tenant(
            str(current_user.tenant_id).lower(),
            {
                "type": "CALL_ENDED",
                "room_id": req.room_id,
                "ended_by_id": str(current_user.id),
                "ended_by_name": current_user.full_name,
            },
        )

    return {"status": "ended"}


@router.websocket("/ws/{room_id}")
async def webrtc_signaling_endpoint(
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
        user = (
            await db.execute(select(User).where(User.id == user_id))
        ).scalar_one_or_none()
        if not user:
            await websocket.close(code=1008)
            return
        user_name = user.full_name
        user_role = user.role.value if hasattr(user.role, "value") else str(user.role)
        tenant_id_str = str(user.tenant_id).lower() if user.tenant_id else None

    r_key = str(room_id).lower()
    meta = call_room_meta.get(r_key, {})
    if not _is_user_allowed_in_room(meta, str(user_id).lower()):
        await websocket.close(code=1008)
        return

    await websocket.accept()

    first_peer = False
    if r_key not in call_rooms:
        call_rooms[r_key] = {}
        first_peer = True

    if r_key in active_call_sessions:
        active_call_sessions[r_key]["answered_user_ids"].add(str(user_id).lower())

    is_host = user_role in CALL_HOST_ROLES or meta.get("host_id") == str(user_id)
    room_call_type = meta.get("call_type", "video")

    # Notify tenant that meeting is live when first peer enters
    if first_peer and tenant_id_str:
        try:
            await manager.broadcast_to_tenant(
                tenant_id_str,
                {
                    "type": "CALL_STARTED",
                    "room_id": room_id,
                    "caller_name": user_name,
                    "call_type": room_call_type,
                },
            )
        except Exception:
            pass

    try:
        await websocket.send_json({
            "type": "room-info",
            "call_type": room_call_type,
        })
    except Exception:
        pass

    for conn, info in list(call_rooms[r_key].items()):
        if conn != websocket:
            try:
                await websocket.send_json({
                    "type": "existing-peer",
                    "peer_id": info["user_id"],
                    "peer_name": info["user_name"],
                    "peer_role": info["user_role"],
                })
            except Exception:
                pass

    call_rooms[r_key][websocket] = {
        "user_id": str(user_id),
        "user_name": user_name,
        "user_role": user_role,
        "is_host": is_host,
    }

    for conn, info in list(call_rooms[r_key].items()):
        if conn != websocket:
            try:
                await conn.send_json({
                    "type": "peer-joined",
                    "peer_id": str(user_id),
                    "peer_name": user_name,
                    "peer_role": user_role,
                })
            except Exception:
                pass

    try:
        while True:
            data = await websocket.receive_json()
            msg_type = data.get("type")
            target_peer_id = data.get("target_peer_id")

            if msg_type == "host-end-meeting" and is_host:
                for conn in list(call_rooms[r_key].keys()):
                    try:
                        await conn.send_json({
                            "type": "meeting-ended-by-host",
                            "message": "The meeting was ended by the President / Host.",
                        })
                    except Exception:
                        pass
                if r_key in call_room_meta:
                    del call_room_meta[r_key]
                if tenant_id_str:
                    await manager.broadcast_to_tenant(
                        tenant_id_str,
                        {"type": "CALL_ENDED", "room_id": room_id, "ended_by_id": str(user_id)},
                    )
                break

            if msg_type == "host-mute-peer" and is_host:
                for conn, info in list(call_rooms[r_key].items()):
                    if info["user_id"] == target_peer_id:
                        try:
                            await conn.send_json({"type": "force-mute"})
                        except Exception:
                            pass
                continue

            if msg_type == "host-stop-video-peer" and is_host:
                for conn, info in list(call_rooms[r_key].items()):
                    if info["user_id"] == target_peer_id:
                        try:
                            await conn.send_json({"type": "force-stop-video"})
                        except Exception:
                            pass
                continue

            if msg_type == "host-kick-peer" and is_host:
                for conn, info in list(call_rooms[r_key].items()):
                    if info["user_id"] == target_peer_id:
                        try:
                            await conn.send_json({"type": "force-kick"})
                            await conn.close()
                        except Exception:
                            pass
                continue

            if target_peer_id:
                for conn, info in list(call_rooms[r_key].items()):
                    if info["user_id"].lower() == str(target_peer_id).lower():
                        try:
                            await conn.send_json(data)
                        except Exception:
                            pass
            else:
                for conn in list(call_rooms[r_key].keys()):
                    if conn != websocket:
                        try:
                            await conn.send_json(data)
                        except Exception:
                            pass
    except (WebSocketDisconnect, Exception):
        pass
    finally:
        was_host_leaving = is_host and (
            "club-meeting" in r_key or "group-meeting" in r_key or "event-call" in r_key
        )

        if r_key in call_rooms:
            call_rooms[r_key].pop(websocket, None)

            if was_host_leaving and call_rooms[r_key]:
                for conn in list(call_rooms[r_key].keys()):
                    try:
                        await conn.send_json({
                            "type": "meeting-ended-by-host",
                            "message": "The Host has left. The meeting has ended.",
                        })
                    except Exception:
                        pass
                call_rooms[r_key].clear()
                if r_key in call_room_meta:
                    del call_room_meta[r_key]

            if not call_rooms[r_key]:
                del call_rooms[r_key]
                if r_key in call_room_meta:
                    del call_room_meta[r_key]

        if was_host_leaving and tenant_id_str:
            try:
                await manager.broadcast_to_tenant(
                    tenant_id_str,
                    {"type": "CALL_ENDED", "room_id": room_id, "ended_by_id": str(user_id)},
                )
            except Exception:
                pass

        # Broadcast live call ended if room is completely empty
        if r_key not in call_rooms and tenant_id_str:
            try:
                await manager.broadcast_to_tenant(
                    tenant_id_str,
                    {"type": "CALL_ENDED", "room_id": room_id},
                )
            except Exception:
                pass

        if r_key in call_rooms:
            for conn in list(call_rooms[r_key].keys()):
                try:
                    await conn.send_json({
                        "type": "peer-left",
                        "peer_id": str(user_id),
                        "peer_name": user_name,
                    })
                except Exception:
                    pass