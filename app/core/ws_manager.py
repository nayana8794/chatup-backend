# chatup/backend/app/core/ws_manager.py
from typing import Dict, Set, Optional, List
from datetime import datetime, timedelta
from fastapi import WebSocket


class ConnectionManager:
    def __init__(self):
        # Room-level active WebSockets: { room_id: Set[WebSocket] }
        self.active_rooms: Dict[str, Set[WebSocket]] = {}
        # Tenant-level active WebSockets for global notifications: { tenant_id: Set[WebSocket] }
        self.active_tenants: Dict[str, Set[WebSocket]] = {}
        # Reference-counted online users per tenant: { tenant_id: { user_id: connection_count } }
        self.online_users: Dict[str, Dict[str, int]] = {}
        # Real-time Document Locks: { minute_id: dict }
        self.mom_locks: Dict[str, dict] = {}

    async def connect_room(self, room_id: str, websocket: WebSocket):
        await websocket.accept()
        r_key = str(room_id).lower()
        if r_key not in self.active_rooms:
            self.active_rooms[r_key] = set()
        self.active_rooms[r_key].add(websocket)

    def disconnect_room(self, room_id: str, websocket: WebSocket):
        r_key = str(room_id).lower()
        if r_key in self.active_rooms:
            self.active_rooms[r_key].discard(websocket)
            if not self.active_rooms[r_key]:
                del self.active_rooms[r_key]

    async def broadcast_to_room(self, room_id: str, message_data: dict):
        r_key = str(room_id).lower()
        if r_key in self.active_rooms:
            for connection in list(self.active_rooms[r_key]):
                try:
                    await connection.send_json(message_data)
                except Exception:
                    self.disconnect_room(r_key, connection)

    async def broadcast_to_room_except(
        self, room_id: str, message_data: dict, exclude_ws: WebSocket
    ):
        """Broadcasts ephemeral events (e.g. typing indicator) to everyone except the sender socket."""
        r_key = str(room_id).lower()
        if r_key in self.active_rooms:
            for connection in list(self.active_rooms[r_key]):
                if connection is exclude_ws:
                    continue
                try:
                    await connection.send_json(message_data)
                except Exception:
                    self.disconnect_room(r_key, connection)

    async def connect_tenant(self, tenant_id: str, websocket: WebSocket):
        await websocket.accept()
        t_key = str(tenant_id).lower()
        if t_key not in self.active_tenants:
            self.active_tenants[t_key] = set()
        self.active_tenants[t_key].add(websocket)

    def disconnect_tenant(self, tenant_id: str, websocket: WebSocket):
        t_key = str(tenant_id).lower()
        if t_key in self.active_tenants:
            self.active_tenants[t_key].discard(websocket)
            if not self.active_tenants[t_key]:
                del self.active_tenants[t_key]

    def mark_user_online(self, tenant_id: str, user_id: str) -> bool:
        """Increments active tab count. Returns True only when transitioning offline -> online."""
        t_key = str(tenant_id).lower()
        u_key = str(user_id).lower()
        tenant_map = self.online_users.setdefault(t_key, {})
        prev_count = tenant_map.get(u_key, 0)
        tenant_map[u_key] = prev_count + 1
        return prev_count == 0

    def mark_user_offline(self, tenant_id: str, user_id: str) -> bool:
        """Decrements active tab count. Returns True only when transitioning online -> offline."""
        t_key = str(tenant_id).lower()
        u_key = str(user_id).lower()
        tenant_map = self.online_users.get(t_key)
        if not tenant_map or u_key not in tenant_map:
            return False
        next_count = tenant_map[u_key] - 1
        if next_count <= 0:
            del tenant_map[u_key]
            if not tenant_map:
                del self.online_users[t_key]
            return True
        tenant_map[u_key] = next_count
        return False

    def get_online_user_ids(self, tenant_id: str) -> List[str]:
        t_key = str(tenant_id).lower()
        return list(self.online_users.get(t_key, {}).keys())

    def is_user_online(self, tenant_id: str, user_id: str) -> bool:
        t_key = str(tenant_id).lower()
        u_key = str(user_id).lower()
        return self.online_users.get(t_key, {}).get(u_key, 0) > 0

    async def broadcast_to_tenant(self, tenant_id: str, event_data: dict):
        t_key = str(tenant_id).lower()
        for active_t, conns in list(self.active_tenants.items()):
            if active_t.lower() == t_key:
                for connection in list(conns):
                    try:
                        await connection.send_json(event_data)
                    except Exception:
                        self.disconnect_tenant(active_t, connection)

    async def broadcast_global(self, event_data: dict):
        """Broadcasts live platform update events to ALL active connections across all tenants."""
        for active_t, conns in list(self.active_tenants.items()):
            for connection in list(conns):
                try:
                    await connection.send_json(event_data)
                except Exception:
                    self.disconnect_tenant(active_t, connection)

    def acquire_mom_lock(
        self, minute_id: str, user_id: str, user_name: str, user_role: str, force: bool = False
    ) -> tuple[bool, Optional[dict]]:
        now = datetime.utcnow()
        current_lock = self.mom_locks.get(minute_id)

        if current_lock and current_lock["expires_at"] > now:
            if current_lock["user_id"] == user_id or force:
                self.mom_locks[minute_id] = {
                    "minute_id": minute_id,
                    "user_id": user_id,
                    "user_name": user_name,
                    "user_role": user_role,
                    "locked_at": now,
                    "expires_at": now + timedelta(seconds=60),
                }
                return True, self.mom_locks[minute_id]
            return False, current_lock

        self.mom_locks[minute_id] = {
            "minute_id": minute_id,
            "user_id": user_id,
            "user_name": user_name,
            "user_role": user_role,
            "locked_at": now,
            "expires_at": now + timedelta(seconds=60),
        }
        return True, self.mom_locks[minute_id]

    def heartbeat_mom_lock(self, minute_id: str, user_id: str) -> bool:
        current_lock = self.mom_locks.get(minute_id)
        if current_lock and current_lock["user_id"] == user_id:
            current_lock["expires_at"] = datetime.utcnow() + timedelta(seconds=60)
            return True
        return False

    def release_mom_lock(self, minute_id: str, user_id: Optional[str] = None) -> bool:
        current_lock = self.mom_locks.get(minute_id)
        if not current_lock:
            return False
        if user_id is None or current_lock["user_id"] == user_id:
            del self.mom_locks[minute_id]
            return True
        return False

    def get_mom_lock(self, minute_id: str) -> Optional[dict]:
        current_lock = self.mom_locks.get(minute_id)
        if current_lock and current_lock["expires_at"] > datetime.utcnow():
            return current_lock
        return None


manager = ConnectionManager()