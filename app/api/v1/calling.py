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
import aiohttp
import jwt

from app.core.config import settings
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
    host_id: Optional[str] = None
    original_host_id: Optional[str] = None
    participant_count: int = 0
    call_type: str = "video"
    is_selected_group: bool = False
    meeting_title: Optional[str] = None


def _is_user_allowed_in_room(meta: dict, user_id_str: str) -> bool:
    allowed: Optional[Set[str]] = meta.get("allowed_user_ids")
    if allowed is None:
        return True
    return user_id_str.lower() in allowed


def _is_actual_host(meta: dict, user_id_str: str) -> bool:
    host_id = meta.get("host_id")
    if not host_id:
        return False
    return str(host_id).lower() == user_id_str.lower()


def _can_user_share_screen(meta: dict, user_id_str: str) -> bool:
    uid = user_id_str.lower()
    if _is_actual_host(meta, uid):
        return True
    allowed_set: Set[str] = meta.get("screen_share_allowed_ids") or set()
    return uid in allowed_set


def _get_screen_share_allowed_list(meta: dict) -> List[str]:
    allowed_set: Set[str] = meta.get("screen_share_allowed_ids") or set()
    host_id = meta.get("host_id")
    result = set(str(uid).lower() for uid in allowed_set)
    if host_id:
        result.add(str(host_id).lower())
    return list(result)


def _sync_room_host_flags(r_key: str, active_host_id: str):
    host_lower = str(active_host_id).lower()
    for info in call_rooms.get(r_key, {}).values():
        info["is_host"] = str(info.get("user_id", "")).lower() == host_lower


def _pick_fallback_host(r_key: str, excluded_ws: Optional[WebSocket] = None) -> Optional[dict]:
    """Selects next temporary host when current host leaves without ending the call (prefers officers)."""
    candidates = [
        info
        for conn, info in call_rooms.get(r_key, {}).items()
        if conn != excluded_ws
    ]
    if not candidates:
        return None
    for info in candidates:
        if info.get("user_role") in CALL_HOST_ROLES:
            return info
    return candidates[0]


@router.get("/ice-servers")
async def get_webrtc_ice_servers(
    _: User = Depends(get_current_user),
):
    """Returns dynamic STUN + TURN/TURNS (TCP/TLS 443) ICE servers for reliable VPN & NAT traversal."""
    stun_servers = [
        {"urls": "stun:stun.l.google.com:19302"},
        {"urls": "stun:stun1.l.google.com:19302"},
        {"urls": "stun:stun.cloudflare.com:3478"},
    ]

    # 1. Cloudflare Calls TURN (Recommended: 1,000 GB/month free, EU edge + TLS 443 for VPNs)
    if settings.CLOUDFLARE_TURN_TOKEN_ID and settings.CLOUDFLARE_TURN_API_TOKEN:
        try:
            cf_url = (
                f"https://rtc.live.cloudflare.com/v1/turn/keys/"
                f"{settings.CLOUDFLARE_TURN_TOKEN_ID.strip()}/credentials/generate"
            )
            async with aiohttp.ClientSession() as session:
                async with session.post(
                    cf_url,
                    headers={
                        "Authorization": f"Bearer {settings.CLOUDFLARE_TURN_API_TOKEN.strip()}",
                        "Content-Type": "application/json",
                    },
                    json={"ttl": 86400},
                    timeout=aiohttp.ClientTimeout(total=4),
                ) as resp:
                    if 200 <= resp.status < 300:
                        data = await resp.json()
                        ice_list = data.get("iceServers")
                        if isinstance(ice_list, dict):
                            ice_list = [ice_list]
                        if isinstance(ice_list, list) and len(ice_list) > 0:
                            return {
                                "iceServers": stun_servers + ice_list,
                                "has_dedicated_turn": True,
                            }
        except Exception:
            pass

    # 2. Metered Dedicated TURN API
    if settings.METERED_TURN_DOMAIN and settings.METERED_TURN_API_KEY:
        try:
            m_url = (
                f"https://{settings.METERED_TURN_DOMAIN.strip()}/api/v1/turn/credentials"
                f"?apiKey={settings.METERED_TURN_API_KEY.strip()}"
            )
            async with aiohttp.ClientSession() as session:
                async with session.get(m_url, timeout=aiohttp.ClientTimeout(total=4)) as resp:
                    if 200 <= resp.status < 300:
                        ice_list = await resp.json()
                        if isinstance(ice_list, list) and len(ice_list) > 0:
                            return {
                                "iceServers": stun_servers + ice_list,
                                "has_dedicated_turn": True,
                            }
        except Exception:
            pass

    # 3. Custom Static TURN URLs (e.g. Coturn / Twilio / Xirsys)
    if settings.TURN_URLS and settings.TURN_USERNAME and settings.TURN_CREDENTIAL:
        url_list = [u.strip() for u in settings.TURN_URLS.split(",") if u.strip()]
        if url_list:
            return {
                "iceServers": [
                    *stun_servers,
                    {
                        "urls": url_list,
                        "username": settings.TURN_USERNAME.strip(),
                        "credential": settings.TURN_CREDENTIAL.strip(),
                    },
                ],
                "has_dedicated_turn": True,
            }

    # 4. Fallback Public Relay (UDP + TCP + TLS 443 for VPN traversal)
    return {
        "iceServers": [
            *stun_servers,
            {
                "urls": [
                    "turn:openrelay.metered.ca:80",
                    "turn:openrelay.metered.ca:80?transport=tcp",
                    "turn:openrelay.metered.ca:443",
                    "turn:openrelay.metered.ca:443?transport=tcp",
                    "turns:openrelay.metered.ca:443?transport=tcp",
                ],
                "username": "openrelayproject",
                "credential": "openrelayproject",
            },
        ],
        "has_dedicated_turn": False,
    }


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
    host_id = None
    original_host_id = None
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
        host_id = meta.get("host_id")
        original_host_id = meta.get("original_host_id") or host_id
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
                host_id = meta.get("host_id")
                original_host_id = meta.get("original_host_id") or host_id
                call_type = sess.get("call_type", "video")
                is_selected_group = bool(meta.get("is_selected_group", False))
                meeting_title = meta.get("meeting_title")
                break

    return ActiveCallStatusResponse(
        is_active=bool(active_room),
        room_id=active_room,
        caller_name=caller_name,
        host_id=str(host_id).lower() if host_id else None,
        original_host_id=str(original_host_id).lower() if original_host_id else None,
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
        "host_id": str(meta.get("host_id")).lower() if meta.get("host_id") else None,
        "original_host_id": str(meta.get("original_host_id")).lower() if meta.get("original_host_id") else None,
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
    host_id_str = str(current_user.id).lower()
    r_key = str(req.room_id).lower()
    clean_call_type = req.call_type.lower()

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

    if r_key not in call_room_meta:
        allowed_set: Optional[Set[str]] = None
        if is_direct and req.target_user_id:
            allowed_set = {host_id_str, str(req.target_user_id).lower()}
        elif is_selected_group:
            allowed_set = {host_id_str, *[str(uid).lower() for uid in selected_ids]}

        call_room_meta[r_key] = {
            "call_type": clean_call_type,
            "host_id": host_id_str,
            "original_host_id": host_id_str,
            "tenant_id": tenant_id_str,
            "is_direct": is_direct,
            "is_selected_group": is_selected_group,
            "allowed_user_ids": allowed_set,
            "screen_share_allowed_ids": {host_id_str},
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
        call_room_meta[r_key].setdefault("screen_share_allowed_ids", set())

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

    await manager.broadcast_to_tenant(tenant_id_str, payload)

    call_url = f"/calling?room={req.room_id}&type={clean_call_type}&autoJoin=true"

    if is_direct and req.target_user_id:
        background_tasks.add_task(
            dispatch_push_to_users,
            user_ids=[req.target_user_id],
            title=f"Incoming {clean_call_type.capitalize()} Call",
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
            title=title_label,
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
                title="Live Club Meeting",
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
        "host_id": host_id_str,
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
):
    """Terminates the entire room strictly when called by the active call Host."""
    r_key = str(req.room_id).lower()
    my_uid_str = str(current_user.id).lower()
    meta = call_room_meta.get(r_key)

    if meta and meta.get("host_id") and not _is_actual_host(meta, my_uid_str):
        raise HTTPException(
            status_code=403,
            detail="Only the call host can end this meeting for everyone.",
        )

    if r_key in call_room_meta:
        del call_room_meta[r_key]

    if r_key in call_rooms:
        for conn in list(call_rooms[r_key].keys()):
            try:
                await conn.send_json({
                    "type": "meeting-ended-by-host",
                    "message": "The meeting was ended by the host.",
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
                title="Missed Call",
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
    user_id_str = str(user_id).lower()

    if r_key not in call_room_meta:
        call_room_meta[r_key] = {
            "call_type": "video",
            "host_id": user_id_str,
            "original_host_id": user_id_str,
            "tenant_id": tenant_id_str,
            "is_direct": r_key.startswith("direct-"),
            "is_selected_group": r_key.startswith("group-meeting-"),
            "allowed_user_ids": None,
            "screen_share_allowed_ids": {user_id_str},
            "meeting_title": None,
        }

    meta = call_room_meta[r_key]
    if not _is_user_allowed_in_room(meta, user_id_str):
        await websocket.close(code=1008)
        return

    if not meta.get("host_id"):
        meta["host_id"] = user_id_str
        meta.setdefault("original_host_id", user_id_str)
        meta.setdefault("screen_share_allowed_ids", set()).add(user_id_str)

    if not meta.get("original_host_id"):
        meta["original_host_id"] = meta["host_id"]

    await websocket.accept()

    first_peer = False
    if r_key not in call_rooms:
        call_rooms[r_key] = {}
        first_peer = True

    stale_conns = [
        conn
        for conn, info in list(call_rooms[r_key].items())
        if str(info.get("user_id", "")).lower() == user_id_str
    ]
    for old_conn in stale_conns:
        call_rooms[r_key].pop(old_conn, None)
        try:
            await old_conn.close()
        except Exception:
            pass
    if stale_conns:
        for conn in list(call_rooms[r_key].keys()):
            try:
                await conn.send_json({
                    "type": "peer-left",
                    "peer_id": str(user_id),
                    "peer_name": user_name,
                })
            except Exception:
                pass

    if r_key in active_call_sessions:
        active_call_sessions[r_key]["answered_user_ids"].add(user_id_str)

    original_host_id = str(meta.get("original_host_id") or "").lower()
    reclaimed_host = False
    if original_host_id and user_id_str == original_host_id and str(meta.get("host_id") or "").lower() != original_host_id:
        meta["host_id"] = original_host_id
        meta.setdefault("screen_share_allowed_ids", set()).add(original_host_id)
        _sync_room_host_flags(r_key, original_host_id)
        reclaimed_host = True

    is_host = _is_actual_host(meta, user_id_str)
    room_call_type = meta.get("call_type", "video")
    can_share_screen = _can_user_share_screen(meta, user_id_str)
    allowed_share_list = _get_screen_share_allowed_list(meta)

    if first_peer and tenant_id_str:
        try:
            await manager.broadcast_to_tenant(
                tenant_id_str,
                {
                    "type": "CALL_STARTED",
                    "room_id": room_id,
                    "caller_name": user_name,
                    "host_id": str(meta.get("host_id")).lower(),
                    "call_type": room_call_type,
                },
            )
        except Exception:
            pass

    try:
        await websocket.send_json({
            "type": "room-info",
            "call_type": room_call_type,
            "host_id": str(meta.get("host_id")).lower(),
            "original_host_id": original_host_id,
            "is_host": is_host,
            "can_share_screen": can_share_screen,
            "screen_share_allowed_ids": allowed_share_list,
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
                    "is_host": info.get("is_host", False),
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
                    "is_host": is_host,
                })
            except Exception:
                pass

    if reclaimed_host:
        for conn in list(call_rooms[r_key].keys()):
            try:
                await conn.send_json({
                    "type": "host-changed",
                    "host_id": original_host_id,
                    "original_host_id": original_host_id,
                    "new_host_name": user_name,
                    "reason": "reclaimed",
                    "screen_share_allowed_ids": allowed_share_list,
                })
            except Exception:
                pass

    explicitly_ended_by_host = False

    try:
        while True:
            data = await websocket.receive_json()
            msg_type = data.get("type")
            target_peer_id = data.get("target_peer_id")
            target_uid_lower = str(target_peer_id).lower() if target_peer_id else ""

            current_meta = call_room_meta.get(r_key, {})
            currently_host = _is_actual_host(current_meta, user_id_str)

            if msg_type == "host-end-meeting":
                if not currently_host:
                    continue
                explicitly_ended_by_host = True
                for conn in list(call_rooms.get(r_key, {}).keys()):
                    try:
                        await conn.send_json({
                            "type": "meeting-ended-by-host",
                            "message": "The meeting was ended by the host.",
                        })
                    except Exception:
                        pass
                call_rooms.pop(r_key, None)
                call_room_meta.pop(r_key, None)
                active_call_sessions.pop(r_key, None)
                if tenant_id_str:
                    await manager.broadcast_to_tenant(
                        tenant_id_str,
                        {"type": "CALL_ENDED", "room_id": room_id, "ended_by_id": str(user_id)},
                    )
                break

            if msg_type == "host-transfer" and currently_host and target_uid_lower:
                new_host_info = None
                for info in call_rooms.get(r_key, {}).values():
                    if str(info.get("user_id", "")).lower() == target_uid_lower:
                        new_host_info = info
                        break
                if new_host_info:
                    current_meta["host_id"] = target_uid_lower
                    current_meta.setdefault("screen_share_allowed_ids", set()).add(target_uid_lower)
                    _sync_room_host_flags(r_key, target_uid_lower)
                    updated_share = _get_screen_share_allowed_list(current_meta)
                    for conn in list(call_rooms.get(r_key, {}).keys()):
                        try:
                            await conn.send_json({
                                "type": "host-changed",
                                "host_id": target_uid_lower,
                                "original_host_id": str(current_meta.get("original_host_id") or "").lower(),
                                "new_host_name": new_host_info.get("user_name", "Member"),
                                "reason": "transferred",
                                "screen_share_allowed_ids": updated_share,
                            })
                        except Exception:
                            pass
                continue

            if msg_type == "host-mute-peer" and currently_host:
                for conn, info in list(call_rooms.get(r_key, {}).items()):
                    if info["user_id"].lower() == target_uid_lower:
                        try:
                            await conn.send_json({"type": "force-mute"})
                        except Exception:
                            pass
                continue

            if msg_type == "host-stop-video-peer" and currently_host:
                for conn, info in list(call_rooms.get(r_key, {}).items()):
                    if info["user_id"].lower() == target_uid_lower:
                        try:
                            await conn.send_json({"type": "force-stop-video"})
                        except Exception:
                            pass
                continue

            if msg_type == "host-kick-peer" and currently_host:
                for conn, info in list(call_rooms.get(r_key, {}).items()):
                    if info["user_id"].lower() == target_uid_lower:
                        try:
                            await conn.send_json({"type": "force-kick"})
                            await conn.close()
                        except Exception:
                            pass
                continue

            if msg_type == "request-screen-share":
                active_host_uid = str(current_meta.get("host_id") or "").lower()
                if active_host_uid and active_host_uid != user_id_str:
                    for conn, info in list(call_rooms.get(r_key, {}).items()):
                        if str(info.get("user_id", "")).lower() == active_host_uid:
                            try:
                                await conn.send_json({
                                    "type": "screen-share-requested",
                                    "requester_id": user_id_str,
                                    "requester_name": user_name,
                                    "requester_role": user_role,
                                })
                            except Exception:
                                pass
                continue

            if msg_type == "host-grant-screen-share" and currently_host and target_uid_lower:
                allowed_share = current_meta.setdefault("screen_share_allowed_ids", set())
                allowed_share.add(target_uid_lower)
                updated_list = _get_screen_share_allowed_list(current_meta)
                for conn in list(call_rooms.get(r_key, {}).keys()):
                    try:
                        await conn.send_json({
                            "type": "screen-share-permission",
                            "target_peer_id": target_uid_lower,
                            "allowed": True,
                            "screen_share_allowed_ids": updated_list,
                        })
                    except Exception:
                        pass
                continue

            if msg_type == "host-revoke-screen-share" and currently_host and target_uid_lower:
                if not _is_actual_host(current_meta, target_uid_lower):
                    allowed_share = current_meta.setdefault("screen_share_allowed_ids", set())
                    allowed_share.discard(target_uid_lower)
                    updated_list = _get_screen_share_allowed_list(current_meta)
                    for conn in list(call_rooms.get(r_key, {}).keys()):
                        try:
                            await conn.send_json({
                                "type": "screen-share-permission",
                                "target_peer_id": target_uid_lower,
                                "allowed": False,
                                "screen_share_allowed_ids": updated_list,
                            })
                            await conn.send_json({
                                "type": "screen-share-stopped",
                                "sender_id": target_uid_lower,
                            })
                        except Exception:
                            pass
                continue

            if msg_type == "screen-share-started":
                if not _can_user_share_screen(current_meta, user_id_str):
                    try:
                        await websocket.send_json({
                            "type": "screen-share-permission",
                            "target_peer_id": user_id_str,
                            "allowed": False,
                            "screen_share_allowed_ids": _get_screen_share_allowed_list(current_meta),
                        })
                    except Exception:
                        pass
                    continue

            if target_peer_id:
                for conn, info in list(call_rooms.get(r_key, {}).items()):
                    if info["user_id"].lower() == target_uid_lower:
                        try:
                            await conn.send_json(data)
                        except Exception:
                            pass
            else:
                for conn in list(call_rooms.get(r_key, {}).keys()):
                    if conn != websocket:
                        try:
                            await conn.send_json(data)
                        except Exception:
                            pass
    except (WebSocketDisconnect, Exception):
        pass
    finally:
        if r_key in call_rooms and websocket in call_rooms[r_key]:
            call_rooms[r_key].pop(websocket, None)

            if len(call_rooms[r_key]) == 0:
                del call_rooms[r_key]
                call_room_meta.pop(r_key, None)
                active_call_sessions.pop(r_key, None)
                if tenant_id_str and not explicitly_ended_by_host:
                    try:
                        await manager.broadcast_to_tenant(
                            tenant_id_str,
                            {"type": "CALL_ENDED", "room_id": room_id},
                        )
                    except Exception:
                        pass
            else:
                for conn in list(call_rooms[r_key].keys()):
                    try:
                        await conn.send_json({
                            "type": "peer-left",
                            "peer_id": str(user_id),
                            "peer_name": user_name,
                        })
                    except Exception:
                        pass

                current_meta = call_room_meta.get(r_key)
                if current_meta and str(current_meta.get("host_id") or "").lower() == user_id_str:
                    next_host = _pick_fallback_host(r_key)
                    if next_host:
                        next_host_id = str(next_host["user_id"]).lower()
                        current_meta["host_id"] = next_host_id
                        current_meta.setdefault("screen_share_allowed_ids", set()).add(next_host_id)
                        _sync_room_host_flags(r_key, next_host_id)
                        updated_share = _get_screen_share_allowed_list(current_meta)
                        for conn in list(call_rooms[r_key].keys()):
                            try:
                                await conn.send_json({
                                    "type": "host-changed",
                                    "host_id": next_host_id,
                                    "original_host_id": str(current_meta.get("original_host_id") or "").lower(),
                                    "new_host_name": next_host.get("user_name", "Member"),
                                    "reason": "auto",
                                    "screen_share_allowed_ids": updated_share,
                                })
                            except Exception:
                                pass