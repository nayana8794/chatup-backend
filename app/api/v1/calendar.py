# chatup/backend/app/api/v1/calendar.py
import uuid
import calendar as py_calendar
from datetime import datetime, timedelta, timezone
from typing import List, Optional, Dict, Any
from fastapi import APIRouter, Depends, HTTPException, Query
from fastapi.responses import Response
from sqlalchemy.ext.asyncio import AsyncSession
from sqlalchemy import select, and_, func

from app.core.database import get_db
from app.core.deps import get_current_user
from app.core.ws_manager import manager
from app.models.calendar_entry import CalendarEntry, EventCallConfig
from app.models.event import Event, EventRSVP, RSVPStatus
from app.models.event_proposal import EventProposal, ProposalStatus
from app.models.meeting_minute import MeetingMinute, MinuteStatus
from app.models.user import User
from app.schemas.calendar import (
    CalendarEntryCreateRequest,
    CalendarEntryUpdateRequest,
    CalendarMoveRequest,
    CalendarMeetingRSVPRequest,
    EventCallConfigRequest,
    EventCallConfigResponse,
    CalendarEntryResponse,
    CalendarUnifiedItem,
    CalendarSourceType,
    CalendarVisibility,
    RecurrenceRule,
)

router = APIRouter(prefix="/calendar", tags=["Unified ChatUp Calendar"])

CALENDAR_MANAGERS = {
    "SUPER_ADMIN",
    "PRESIDENT",
    "VICE_PRESIDENT",
    "SECRETARY",
    "VICE_SECRETARY",
    "PLANNER",
    "VICE_PLANNER",
    "TREASURER",
}

EVENT_MANAGERS = {
    "SUPER_ADMIN",
    "PRESIDENT",
    "VICE_PRESIDENT",
    "PLANNER",
    "VICE_PLANNER",
}

# Special elevated authorization for deleting finished/historical club records
PAST_DELETE_AUTHORIZED_ROLES = {
    "SUPER_ADMIN",
    "PRESIDENT",
    "VICE_PRESIDENT",
}

MOM_MANAGERS = {
    "SUPER_ADMIN",
    "PRESIDENT",
    "VICE_PRESIDENT",
    "SECRETARY",
    "VICE_SECRETARY",
}

BOARD_ROLES = {
    "SUPER_ADMIN",
    "DISTRICT_GOVERNOR",
    "PRESIDENT",
    "VICE_PRESIDENT",
    "SECRETARY",
    "VICE_SECRETARY",
    "TREASURER",
    "VICE_TREASURER",
    "PLANNER",
    "VICE_PLANNER",
}

DEFAULT_COLORS = {
    "REGULAR_MEETING": "#002F6C",
    "BOARD_MEETING": "#C2185B",
    "CHARITY_PROJECT": "#2E7D32",
    "SOCIAL_EVENT": "#E65100",
    "PLANNED_MEETING": "#1E88E5",
    "COMMITTEE_MEETING": "#5E35B1",
    "GENERAL_ASSEMBLY": "#00695C",
    "TASK_DEADLINE": "#F57C00",
    "REMINDER": "#00897B",
    "CLUB_HOLIDAY": "#43A047",
    "PROPOSAL": "#8E24AA",
    "MEETING_MINUTE": "#546E7A",
}


def _role_str(user: User) -> str:
    return user.role.value if hasattr(user.role, "value") else str(user.role)


def _to_naive_utc(dt: Optional[datetime]) -> Optional[datetime]:
    if dt is None:
        return None
    if dt.tzinfo is not None:
        return dt.astimezone(timezone.utc).replace(tzinfo=None)
    return dt


def _is_entry_finished(start_dt: datetime, end_dt: Optional[datetime], all_day: bool, now: datetime) -> bool:
    effective_end = end_dt or start_dt
    if all_day and not end_dt:
        effective_end = start_dt.replace(hour=23, minute=59, second=59)
    return effective_end <= now


def _add_months(dt: datetime, months: int) -> datetime:
    month_idx = dt.month - 1 + months
    year = dt.year + month_idx // 12
    month = month_idx % 12 + 1
    max_day = py_calendar.monthrange(year, month)[1]
    day = min(dt.day, max_day)
    return dt.replace(year=year, month=month, day=day)


def _add_years(dt: datetime, years: int) -> datetime:
    year = dt.year + years
    max_day = py_calendar.monthrange(year, dt.month)[1]
    day = min(dt.day, max_day)
    return dt.replace(year=year, day=day)


def _expand_occurrences(
    entry: CalendarEntry,
    range_start: datetime,
    range_end: datetime,
) -> List[tuple[datetime, Optional[datetime], bool]]:
    """Expands a CalendarEntry into concrete (start, end, is_recurring) tuples within [range_start, range_end]."""
    rule = (entry.recurrence_rule or "NONE").upper()
    base_start = entry.start_time
    base_end = entry.end_time
    duration = (base_end - base_start) if (base_end and base_end >= base_start) else timedelta(hours=1)

    if rule == "NONE":
        effective_end = base_end or base_start
        if base_start <= range_end and effective_end >= range_start:
            return [(base_start, base_end, False)]
        return []

    until = entry.recurrence_until
    max_count = entry.recurrence_count or 120
    hard_cap = min(max_count, 120)

    occurrences: List[tuple[datetime, Optional[datetime], bool]] = []
    curr_start = base_start
    idx = 0

    while idx < hard_cap:
        if curr_start > range_end:
            break
        if until and curr_start > until:
            break

        curr_end = curr_start + duration if base_end else None
        effective_end = curr_end or curr_start

        if curr_start <= range_end and effective_end >= range_start:
            occurrences.append((curr_start, curr_end, True))

        idx += 1
        if rule == "DAILY":
            curr_start = curr_start + timedelta(days=1)
        elif rule == "WEEKLY":
            curr_start = curr_start + timedelta(weeks=1)
        elif rule == "BIWEEKLY":
            curr_start = curr_start + timedelta(weeks=2)
        elif rule == "MONTHLY":
            curr_start = _add_months(base_start, idx)
        elif rule == "YEARLY":
            curr_start = _add_years(base_start, idx)
        else:
            break

    return occurrences


def _build_entry_response(entry: CalendarEntry, creator_name: Optional[str]) -> CalendarEntryResponse:
    return CalendarEntryResponse(
        id=entry.id,
        tenant_id=entry.tenant_id,
        creator_id=entry.creator_id,
        creator_name=creator_name,
        title=entry.title,
        description=entry.description,
        entry_category=entry.entry_category,
        start_time=entry.start_time,
        end_time=entry.end_time,
        all_day=bool(entry.all_day),
        location=entry.location,
        is_online=bool(entry.is_online),
        meeting_link=entry.meeting_link,
        use_builtin_video=bool(entry.use_builtin_video),
        video_room_id=entry.video_room_id,
        color_hex=entry.color_hex,
        visibility=entry.visibility,
        recurrence_rule=entry.recurrence_rule,
        recurrence_until=entry.recurrence_until,
        recurrence_count=entry.recurrence_count,
        reminders_minutes=list(entry.reminders_minutes or []),
        attendee_user_ids=list(entry.attendee_user_ids or []),
        attendee_responses=dict(entry.attendee_responses or {}),
        linked_event_id=entry.linked_event_id,
        linked_minute_id=entry.linked_minute_id,
        status=entry.status,
        created_at=entry.created_at,
        updated_at=entry.updated_at,
    )


def _resolve_meeting_room_id(
    entry_id: uuid.UUID,
    tenant_id: uuid.UUID,
    use_builtin_video: bool,
    requested_room_id: Optional[str],
    attendee_user_ids: List[str],
    visibility: str,
) -> Optional[str]:
    if not use_builtin_video:
        return None
    if requested_room_id and requested_room_id.strip():
        return requested_room_id.strip()
    if len(attendee_user_ids) > 0 or visibility in {
        CalendarVisibility.BOARD_ONLY.value,
        CalendarVisibility.PRIVATE.value,
    }:
        return f"group-meeting-{str(entry_id).lower()}"
    return f"club-meeting-{str(tenant_id).lower()}"


async def _notify_calendar_sync(tenant_id: Optional[uuid.UUID], event_type: str, data: Optional[dict] = None):
    if not tenant_id:
        return
    try:
        payload = {"type": event_type, **(data or {})}
        await manager.broadcast_to_tenant(str(tenant_id).lower(), payload)
    except Exception:
        pass


@router.get("/feed", response_model=List[CalendarUnifiedItem])
async def get_unified_calendar_feed(
    start: Optional[datetime] = Query(default=None),
    end: Optional[datetime] = Query(default=None),
    include_proposals: bool = Query(default=True),
    include_minutes: bool = Query(default=True),
    current_user: User = Depends(get_current_user),
    db: AsyncSession = Depends(get_db),
):
    """Returns a unified ChatUp Calendar feed combining Club Events, Planned Meetings, Proposals, and MOMs."""
    now = datetime.utcnow().replace(tzinfo=None)
    range_start = _to_naive_utc(start) or (now - timedelta(days=45))
    range_end = _to_naive_utc(end) or (now + timedelta(days=180))

    role = _role_str(current_user)
    is_super = role == "SUPER_ADMIN"
    is_board = role in BOARD_ROLES
    can_manage_events = role in EVENT_MANAGERS
    can_manage_calendar = role in CALENDAR_MANAGERS
    can_delete_past = role in PAST_DELETE_AUTHORIZED_ROLES
    can_manage_mom = role in MOM_MANAGERS
    my_uid_str = str(current_user.id).lower()

    items: List[CalendarUnifiedItem] = []

    # 1. Aggregate Existing Club Events + RSVPs + EventCallConfig
    ev_query = (
        select(Event, User.full_name.label("planner_name"))
        .outerjoin(User, Event.planner_id == User.id)
        .where(
            and_(
                Event.start_time <= range_end,
                func.coalesce(Event.end_time, Event.start_time) >= range_start,
            )
        )
    )
    if not is_super:
        if not current_user.tenant_id:
            ev_query = ev_query.where(False)
        else:
            ev_query = ev_query.where(Event.tenant_id == current_user.tenant_id)

    ev_rows = (await db.execute(ev_query.order_by(Event.start_time.asc()))).all()
    event_ids = [ev.id for ev, _ in ev_rows]

    rsvp_map: Dict[uuid.UUID, List[EventRSVP]] = {}
    call_cfg_map: Dict[uuid.UUID, EventCallConfig] = {}

    if event_ids:
        all_rsvps = (
            await db.execute(select(EventRSVP).where(EventRSVP.event_id.in_(event_ids)))
        ).scalars().all()
        for r in all_rsvps:
            rsvp_map.setdefault(r.event_id, []).append(r)

        try:
            all_cfgs = (
                await db.execute(select(EventCallConfig).where(EventCallConfig.event_id.in_(event_ids)))
            ).scalars().all()
            for cfg in all_cfgs:
                call_cfg_map[cfg.event_id] = cfg
        except Exception:
            pass

    for ev, planner_name in ev_rows:
        rsvps = rsvp_map.get(ev.id, [])
        cfg = call_cfg_map.get(ev.id)
        going = sum(1 for r in rsvps if r.status == RSVPStatus.GOING)
        maybe = sum(1 for r in rsvps if r.status == RSVPStatus.MAYBE)
        declined = sum(1 for r in rsvps if r.status == RSVPStatus.DECLINED)
        total_guests = sum(r.guest_count for r in rsvps if r.status == RSVPStatus.GOING)
        user_rsvp = next((r for r in rsvps if r.user_id == current_user.id), None)

        formatted_shifts: List[Dict[str, Any]] = []
        for s in (ev.duty_shifts or []):
            sid = s.get("id")
            assigned = sum(1 for r in rsvps if r.duty_shift_id == sid and r.status == RSVPStatus.GOING)
            formatted_shifts.append(
                {
                    "id": sid,
                    "title": s.get("title", ""),
                    "start_time": s.get("start_time", ""),
                    "end_time": s.get("end_time", ""),
                    "max_volunteers": s.get("max_volunteers"),
                    "assigned_count": assigned,
                }
            )

        ev_cat = ev.event_type.value if hasattr(ev.event_type, "value") else str(ev.event_type)
        is_future = ev.start_time > now
        is_finished = (ev.end_time or ev.start_time) <= now

        items.append(
            CalendarUnifiedItem(
                id=str(ev.id),
                source_id=str(ev.id),
                source_type=CalendarSourceType.EVENT,
                title=ev.title,
                description=ev.description,
                category=ev_cat,
                start_time=ev.start_time,
                end_time=ev.end_time,
                all_day=False,
                color_hex=DEFAULT_COLORS.get(ev_cat, "#002F6C"),
                location=ev.location,
                is_online=bool(ev.is_online),
                meeting_link=ev.meeting_link,
                use_builtin_video=bool(cfg.use_builtin_video) if cfg else False,
                video_room_id=cfg.video_room_id if cfg else None,
                visibility="CLUB_ALL",
                recurrence_rule="NONE",
                is_recurring_instance=False,
                reminders_minutes=[30],
                attendee_user_ids=list(cfg.invited_user_ids or []) if cfg else [],
                status="CONFIRMED",
                organizer_name=planner_name,
                allows_guests=bool(ev.allows_guests),
                duty_shifts=formatted_shifts,
                going_count=going,
                maybe_count=maybe,
                declined_count=declined,
                total_guests_count=total_guests,
                my_rsvp=user_rsvp.status.value if user_rsvp else None,
                my_guest_count=user_rsvp.guest_count if user_rsvp else 0,
                my_duty_shift_id=user_rsvp.duty_shift_id if user_rsvp else None,
                can_edit=can_manage_events and is_future,
                can_move=can_manage_events and is_future,
                can_delete=can_delete_past if is_finished else can_manage_events,
            )
        )

    # 2. Aggregate Planned Meetings & Calendar Entries (with Recurrence Expansion)
    cal_query = (
        select(CalendarEntry, User.full_name.label("creator_name"))
        .outerjoin(User, CalendarEntry.creator_id == User.id)
    )
    if not is_super:
        if not current_user.tenant_id:
            cal_query = cal_query.where(False)
        else:
            cal_query = cal_query.where(CalendarEntry.tenant_id == current_user.tenant_id)

    cal_rows = (await db.execute(cal_query.order_by(CalendarEntry.start_time.asc()))).all()
    for entry, creator_name in cal_rows:
        if entry.visibility == CalendarVisibility.PRIVATE.value and entry.creator_id != current_user.id and not is_super:
            continue
        if entry.visibility == CalendarVisibility.BOARD_ONLY.value and not is_board:
            continue

        occurrences = _expand_occurrences(entry, range_start, range_end)
        if not occurrences:
            continue

        responses = dict(entry.attendee_responses or {})
        going = sum(1 for v in responses.values() if v == "GOING")
        maybe = sum(1 for v in responses.values() if v == "MAYBE")
        declined = sum(1 for v in responses.values() if v == "DECLINED")
        my_resp = responses.get(my_uid_str)

        is_owner_private = entry.visibility == CalendarVisibility.PRIVATE.value and entry.creator_id == current_user.id
        has_future_manage_perm = is_super or is_owner_private or (can_manage_calendar and entry.visibility != CalendarVisibility.PRIVATE.value)
        has_past_delete_perm = is_super or is_owner_private or (can_delete_past and entry.visibility != CalendarVisibility.PRIVATE.value)

        color = entry.color_hex or DEFAULT_COLORS.get(entry.entry_category, "#1E88E5")
        master_is_finished = _is_entry_finished(entry.start_time, entry.end_time, bool(entry.all_day), now)
        entry_attendees = list(entry.attendee_user_ids or [])

        for idx, (occ_start, occ_end, is_rec) in enumerate(occurrences):
            occ_is_finished = _is_entry_finished(occ_start, occ_end, bool(entry.all_day), now)
            occ_is_future = not occ_is_finished

            can_move_occ = has_future_manage_perm and occ_is_future and (not is_rec or not master_is_finished)
            can_edit_occ = has_future_manage_perm and (not master_is_finished)
            can_delete_occ = has_past_delete_perm if master_is_finished else has_future_manage_perm

            items.append(
                CalendarUnifiedItem(
                    id=f"{entry.id}__{idx}" if is_rec else str(entry.id),
                    source_id=str(entry.id),
                    source_type=CalendarSourceType.PLANNED_MEETING,
                    title=entry.title,
                    description=entry.description,
                    category=entry.entry_category,
                    start_time=occ_start,
                    end_time=occ_end,
                    all_day=bool(entry.all_day),
                    color_hex=color,
                    location=entry.location,
                    is_online=bool(entry.is_online),
                    meeting_link=entry.meeting_link,
                    use_builtin_video=bool(entry.use_builtin_video),
                    video_room_id=entry.video_room_id,
                    visibility=entry.visibility,
                    recurrence_rule=entry.recurrence_rule,
                    recurrence_until=entry.recurrence_until,
                    recurrence_count=entry.recurrence_count,
                    is_recurring_instance=is_rec,
                    reminders_minutes=list(entry.reminders_minutes or []),
                    attendee_user_ids=entry_attendees,
                    status=entry.status,
                    organizer_name=creator_name,
                    going_count=going,
                    maybe_count=maybe,
                    declined_count=declined,
                    my_rsvp=my_resp,
                    linked_minute_id=str(entry.linked_minute_id) if entry.linked_minute_id else None,
                    can_edit=can_edit_occ,
                    can_move=can_move_occ,
                    can_delete=can_delete_occ,
                )
            )

    # 3. Aggregate Tentative Community Event Proposals (Non-approved/Non-rejected)
    if include_proposals and current_user.tenant_id:
        try:
            prop_query = select(EventProposal).where(
                and_(
                    EventProposal.tenant_id == current_user.tenant_id,
                    EventProposal.status.in_(
                        [ProposalStatus.PENDING_ENDORSEMENT, ProposalStatus.PENDING_PRESIDENT_APPROVAL]
                    ),
                    EventProposal.proposed_date >= range_start,
                    EventProposal.proposed_date <= range_end,
                )
            )
            proposals = (await db.execute(prop_query)).scalars().all()
            for p in proposals:
                endorsed_list = list(p.endorsed_user_ids or [])
                items.append(
                    CalendarUnifiedItem(
                        id=f"proposal__{p.id}",
                        source_id=str(p.id),
                        source_type=CalendarSourceType.PROPOSAL,
                        title=p.title,
                        description=p.description,
                        category="PROPOSAL",
                        start_time=p.proposed_date,
                        end_time=p.proposed_date + timedelta(hours=2),
                        all_day=False,
                        color_hex=DEFAULT_COLORS["PROPOSAL"],
                        location=p.location,
                        is_online=False,
                        visibility="CLUB_ALL",
                        recurrence_rule="NONE",
                        status="TENTATIVE",
                        organizer_name=p.proposer_name,
                        endorsed_count=len(endorsed_list),
                        estimated_budget=p.estimated_budget,
                        can_edit=False,
                        can_move=False,
                        can_delete=False,
                    )
                )
        except Exception:
            pass

    # 4. Aggregate Recorded Meeting Minutes (Historical & Published Archive)
    if include_minutes and (current_user.tenant_id or is_super):
        try:
            mom_query = (
                select(MeetingMinute, User.full_name.label("author_name"))
                .outerjoin(User, MeetingMinute.author_id == User.id)
                .where(
                    and_(
                        MeetingMinute.meeting_date >= range_start,
                        MeetingMinute.meeting_date <= range_end,
                    )
                )
            )
            if not is_super:
                mom_query = mom_query.where(MeetingMinute.tenant_id == current_user.tenant_id)
            if not can_manage_mom:
                mom_query = mom_query.where(MeetingMinute.status == MinuteStatus.PUBLISHED)

            mom_rows = (await db.execute(mom_query)).all()
            for minute, author_name in mom_rows:
                items.append(
                    CalendarUnifiedItem(
                        id=f"mom__{minute.id}",
                        source_id=str(minute.id),
                        source_type=CalendarSourceType.MEETING_MINUTE,
                        title=minute.title,
                        description=minute.attendees,
                        category="MEETING_MINUTE",
                        start_time=minute.meeting_date,
                        end_time=minute.meeting_date + timedelta(hours=1),
                        all_day=True,
                        color_hex=DEFAULT_COLORS["MEETING_MINUTE"],
                        location=minute.location,
                        is_online=False,
                        visibility="CLUB_ALL",
                        recurrence_rule="NONE",
                        status="CONFIRMED" if minute.status == MinuteStatus.PUBLISHED else "TENTATIVE",
                        organizer_name=author_name,
                        linked_minute_id=str(minute.id),
                        can_edit=False,
                        can_move=False,
                        can_delete=False,
                    )
                )
        except Exception:
            pass

    items.sort(key=lambda x: x.start_time)
    return items


@router.get("/events/call-configs", response_model=List[EventCallConfigResponse])
async def list_event_call_configs(
    current_user: User = Depends(get_current_user),
    db: AsyncSession = Depends(get_db),
):
    query = select(EventCallConfig)
    if _role_str(current_user) != "SUPER_ADMIN":
        if not current_user.tenant_id:
            return []
        query = query.where(EventCallConfig.tenant_id == current_user.tenant_id)

    configs = (await db.execute(query)).scalars().all()
    return [
        EventCallConfigResponse(
            event_id=c.event_id,
            use_builtin_video=bool(c.use_builtin_video),
            video_room_id=c.video_room_id,
            invited_user_ids=list(c.invited_user_ids or []),
        )
        for c in configs
    ]


@router.put("/events/{event_id}/call-config", response_model=EventCallConfigResponse)
async def upsert_event_call_config(
    event_id: uuid.UUID,
    payload: EventCallConfigRequest,
    current_user: User = Depends(get_current_user),
    db: AsyncSession = Depends(get_db),
):
    role = _role_str(current_user)
    if role not in EVENT_MANAGERS:
        raise HTTPException(status_code=403, detail="Permission denied to configure event video calls")

    event = (await db.execute(select(Event).where(Event.id == event_id))).scalar_one_or_none()
    if not event:
        raise HTTPException(status_code=404, detail="Event not found")

    if role != "SUPER_ADMIN" and event.tenant_id != current_user.tenant_id:
        raise HTTPException(status_code=403, detail="Forbidden")

    room_id = payload.video_room_id.strip() if payload.video_room_id else None
    if payload.use_builtin_video and not room_id:
        room_id = f"event-call-{str(event.id).lower()}"

    clean_invited = list(dict.fromkeys([str(uid).strip() for uid in (payload.invited_user_ids or []) if str(uid).strip()]))

    existing = (
        await db.execute(select(EventCallConfig).where(EventCallConfig.event_id == event_id))
    ).scalar_one_or_none()

    now = datetime.utcnow().replace(tzinfo=None)
    if existing:
        existing.use_builtin_video = payload.use_builtin_video
        existing.video_room_id = room_id if payload.use_builtin_video else None
        existing.invited_user_ids = clean_invited
        existing.updated_at = now
        cfg = existing
    else:
        cfg = EventCallConfig(
            event_id=event.id,
            tenant_id=event.tenant_id,
            use_builtin_video=payload.use_builtin_video,
            video_room_id=room_id if payload.use_builtin_video else None,
            invited_user_ids=clean_invited,
            updated_at=now,
        )
        db.add(cfg)

    await db.commit()
    await db.refresh(cfg)

    await _notify_calendar_sync(
        event.tenant_id,
        "EVENT_UPDATED",
        {"event_id": str(event.id), "title": event.title},
    )

    return EventCallConfigResponse(
        event_id=cfg.event_id,
        use_builtin_video=bool(cfg.use_builtin_video),
        video_room_id=cfg.video_room_id,
        invited_user_ids=list(cfg.invited_user_ids or []),
    )


@router.get("/entries", response_model=List[CalendarEntryResponse])
async def list_calendar_entries(
    current_user: User = Depends(get_current_user),
    db: AsyncSession = Depends(get_db),
):
    role = _role_str(current_user)
    is_super = role == "SUPER_ADMIN"
    is_board = role in BOARD_ROLES

    query = select(CalendarEntry, User.full_name.label("creator_name")).outerjoin(
        User, CalendarEntry.creator_id == User.id
    )
    if not is_super:
        if not current_user.tenant_id:
            return []
        query = query.where(CalendarEntry.tenant_id == current_user.tenant_id)

    rows = (await db.execute(query.order_by(CalendarEntry.start_time.asc()))).all()
    results: List[CalendarEntryResponse] = []
    for entry, creator_name in rows:
        if entry.visibility == CalendarVisibility.PRIVATE.value and entry.creator_id != current_user.id and not is_super:
            continue
        if entry.visibility == CalendarVisibility.BOARD_ONLY.value and not is_board:
            continue
        results.append(_build_entry_response(entry, creator_name))
    return results


@router.post("/entries", response_model=CalendarEntryResponse)
async def create_calendar_entry(
    payload: CalendarEntryCreateRequest,
    current_user: User = Depends(get_current_user),
    db: AsyncSession = Depends(get_db),
):
    if not current_user.tenant_id:
        raise HTTPException(status_code=400, detail="User does not belong to a club workspace")

    role = _role_str(current_user)
    is_personal_private = (
        payload.visibility == CalendarVisibility.PRIVATE
        and payload.entry_category.value in {"REMINDER", "TASK_DEADLINE", "PLANNED_MEETING"}
    )
    if not is_personal_private and role not in CALENDAR_MANAGERS:
        raise HTTPException(
            status_code=403,
            detail="Only Club Officers or Planners can schedule shared club meetings and events",
        )

    start_clean = _to_naive_utc(payload.start_time)
    end_clean = _to_naive_utc(payload.end_time)
    until_clean = _to_naive_utc(payload.recurrence_until)

    if end_clean and start_clean and end_clean < start_clean:
        raise HTTPException(status_code=400, detail="End time cannot be earlier than start time")

    entry_id = uuid.uuid4()
    clean_attendees = list(dict.fromkeys([str(uid).strip() for uid in (payload.attendee_user_ids or []) if str(uid).strip()]))

    video_room = _resolve_meeting_room_id(
        entry_id=entry_id,
        tenant_id=current_user.tenant_id,
        use_builtin_video=payload.use_builtin_video,
        requested_room_id=payload.video_room_id,
        attendee_user_ids=clean_attendees,
        visibility=payload.visibility.value,
    )

    now = datetime.utcnow().replace(tzinfo=None)
    my_uid = str(current_user.id).lower()

    new_entry = CalendarEntry(
        id=entry_id,
        tenant_id=current_user.tenant_id,
        creator_id=current_user.id,
        title=payload.title.strip(),
        description=payload.description.strip() if payload.description else None,
        entry_category=payload.entry_category.value,
        start_time=start_clean,
        end_time=end_clean,
        all_day=payload.all_day,
        location=payload.location.strip() if payload.location else ("Virtual Room" if payload.is_online or payload.use_builtin_video else None),
        is_online=payload.is_online or payload.use_builtin_video,
        meeting_link=payload.meeting_link.strip() if payload.meeting_link else None,
        use_builtin_video=payload.use_builtin_video,
        video_room_id=video_room,
        color_hex=payload.color_hex or DEFAULT_COLORS.get(payload.entry_category.value, "#1E88E5"),
        visibility=payload.visibility.value,
        recurrence_rule=payload.recurrence_rule.value,
        recurrence_until=until_clean,
        recurrence_count=payload.recurrence_count,
        reminders_minutes=payload.reminders_minutes or [],
        attendee_user_ids=clean_attendees,
        attendee_responses={my_uid: "GOING"},
        linked_event_id=payload.linked_event_id,
        linked_minute_id=payload.linked_minute_id,
        status=payload.status.value,
        created_at=now,
        updated_at=now,
    )

    db.add(new_entry)
    await db.commit()
    await db.refresh(new_entry)

    if new_entry.visibility != CalendarVisibility.PRIVATE.value:
        await _notify_calendar_sync(
            new_entry.tenant_id,
            "CALENDAR_UPDATED",
            {"entry_id": str(new_entry.id), "title": new_entry.title, "action": "CREATED"},
        )

    return _build_entry_response(new_entry, current_user.full_name)


@router.put("/entries/{entry_id}", response_model=CalendarEntryResponse)
async def update_calendar_entry(
    entry_id: uuid.UUID,
    payload: CalendarEntryUpdateRequest,
    current_user: User = Depends(get_current_user),
    db: AsyncSession = Depends(get_db),
):
    entry = (await db.execute(select(CalendarEntry).where(CalendarEntry.id == entry_id))).scalar_one_or_none()
    if not entry:
        raise HTTPException(status_code=404, detail="Calendar entry not found")

    role = _role_str(current_user)
    is_super = role == "SUPER_ADMIN"
    if not is_super and entry.tenant_id != current_user.tenant_id:
        raise HTTPException(status_code=403, detail="Forbidden")

    is_private_owner = entry.visibility == CalendarVisibility.PRIVATE.value and entry.creator_id == current_user.id
    if not is_super and not is_private_owner and role not in CALENDAR_MANAGERS:
        raise HTTPException(status_code=403, detail="Permission denied to edit this calendar entry")

    now = datetime.utcnow().replace(tzinfo=None)
    if _is_entry_finished(entry.start_time, entry.end_time, bool(entry.all_day), now):
        raise HTTPException(status_code=400, detail="Finished calendar entries cannot be edited")

    if payload.title is not None:
        entry.title = payload.title.strip()
    if payload.description is not None:
        entry.description = payload.description.strip() if payload.description else None
    if payload.entry_category is not None:
        entry.entry_category = payload.entry_category.value
    if payload.start_time is not None:
        entry.start_time = _to_naive_utc(payload.start_time)
    if payload.end_time is not None:
        entry.end_time = _to_naive_utc(payload.end_time)
    if payload.all_day is not None:
        entry.all_day = payload.all_day
    if payload.location is not None:
        entry.location = payload.location.strip() if payload.location else None
    if payload.is_online is not None:
        entry.is_online = payload.is_online
    if payload.meeting_link is not None:
        entry.meeting_link = payload.meeting_link.strip() if payload.meeting_link else None
    if payload.use_builtin_video is not None:
        entry.use_builtin_video = payload.use_builtin_video
    if payload.video_room_id is not None:
        entry.video_room_id = payload.video_room_id
    if payload.color_hex is not None:
        entry.color_hex = payload.color_hex
    if payload.visibility is not None:
        entry.visibility = payload.visibility.value
    if payload.recurrence_rule is not None:
        entry.recurrence_rule = payload.recurrence_rule.value
    if payload.recurrence_until is not None:
        entry.recurrence_until = _to_naive_utc(payload.recurrence_until)
    if payload.recurrence_count is not None:
        entry.recurrence_count = payload.recurrence_count
    if payload.reminders_minutes is not None:
        entry.reminders_minutes = list(payload.reminders_minutes)
    if payload.attendee_user_ids is not None:
        entry.attendee_user_ids = list(
            dict.fromkeys([str(uid).strip() for uid in payload.attendee_user_ids if str(uid).strip()])
        )
    if payload.linked_event_id is not None:
        entry.linked_event_id = payload.linked_event_id
    if payload.linked_minute_id is not None:
        entry.linked_minute_id = payload.linked_minute_id
    if payload.status is not None:
        entry.status = payload.status.value

    if entry.use_builtin_video:
        entry.video_room_id = _resolve_meeting_room_id(
            entry_id=entry.id,
            tenant_id=entry.tenant_id,
            use_builtin_video=True,
            requested_room_id=payload.video_room_id,
            attendee_user_ids=list(entry.attendee_user_ids or []),
            visibility=entry.visibility,
        )
    else:
        entry.video_room_id = None

    if entry.end_time and entry.start_time and entry.end_time < entry.start_time:
        raise HTTPException(status_code=400, detail="End time cannot be earlier than start time")

    entry.updated_at = now
    await db.commit()
    await db.refresh(entry)

    creator_name = (
        await db.execute(select(User.full_name).where(User.id == entry.creator_id))
    ).scalar_one_or_none()

    if entry.visibility != CalendarVisibility.PRIVATE.value:
        await _notify_calendar_sync(
            entry.tenant_id,
            "CALENDAR_UPDATED",
            {"entry_id": str(entry.id), "title": entry.title, "action": "UPDATED"},
        )

    return _build_entry_response(entry, creator_name)


@router.patch("/entries/{entry_id}/move", response_model=CalendarEntryResponse)
async def move_calendar_entry(
    entry_id: uuid.UUID,
    payload: CalendarMoveRequest,
    current_user: User = Depends(get_current_user),
    db: AsyncSession = Depends(get_db),
):
    """Drag-and-drop reschedule endpoint for future Planned Meetings & Calendar Entries."""
    entry = (await db.execute(select(CalendarEntry).where(CalendarEntry.id == entry_id))).scalar_one_or_none()
    if not entry:
        raise HTTPException(status_code=404, detail="Calendar entry not found")

    role = _role_str(current_user)
    is_super = role == "SUPER_ADMIN"
    if not is_super and entry.tenant_id != current_user.tenant_id:
        raise HTTPException(status_code=403, detail="Forbidden")

    is_private_owner = entry.visibility == CalendarVisibility.PRIVATE.value and entry.creator_id == current_user.id
    if not is_super and not is_private_owner and role not in CALENDAR_MANAGERS:
        raise HTTPException(status_code=403, detail="Permission denied to reschedule this entry")

    now = datetime.utcnow().replace(tzinfo=None)
    if _is_entry_finished(entry.start_time, entry.end_time, bool(entry.all_day), now):
        raise HTTPException(status_code=400, detail="Past or finished meetings cannot be moved")

    new_start = _to_naive_utc(payload.start_time)
    effective_all_day = payload.all_day if payload.all_day is not None else bool(entry.all_day)
    target_check_dt = (
        new_start.replace(hour=23, minute=59, second=59) if (effective_all_day and new_start) else new_start
    )
    if target_check_dt and target_check_dt <= now:
        raise HTTPException(status_code=400, detail="Target date and time must be in the future")

    if payload.end_time is not None:
        new_end = _to_naive_utc(payload.end_time)
    elif entry.end_time and entry.start_time:
        duration = entry.end_time - entry.start_time
        new_end = new_start + duration
    else:
        new_end = None

    entry.start_time = new_start
    entry.end_time = new_end
    if payload.all_day is not None:
        entry.all_day = payload.all_day
    entry.updated_at = now

    await db.commit()
    await db.refresh(entry)

    creator_name = (
        await db.execute(select(User.full_name).where(User.id == entry.creator_id))
    ).scalar_one_or_none()

    if entry.visibility != CalendarVisibility.PRIVATE.value:
        await _notify_calendar_sync(
            entry.tenant_id,
            "CALENDAR_UPDATED",
            {"entry_id": str(entry.id), "title": entry.title, "action": "MOVED"},
        )

    return _build_entry_response(entry, creator_name)


@router.patch("/events/{event_id}/move")
async def move_club_event(
    event_id: uuid.UUID,
    payload: CalendarMoveRequest,
    current_user: User = Depends(get_current_user),
    db: AsyncSession = Depends(get_db),
):
    """Drag-and-drop reschedule endpoint for future Club Events."""
    role = _role_str(current_user)
    if role not in EVENT_MANAGERS:
        raise HTTPException(status_code=403, detail="Only Planner or President can reschedule club events")

    event = (await db.execute(select(Event).where(Event.id == event_id))).scalar_one_or_none()
    if not event:
        raise HTTPException(status_code=404, detail="Event not found")

    if role != "SUPER_ADMIN" and event.tenant_id != current_user.tenant_id:
        raise HTTPException(status_code=403, detail="Forbidden")

    now = datetime.utcnow().replace(tzinfo=None)
    if event.start_time <= now:
        raise HTTPException(status_code=400, detail="Past or already started events cannot be moved")

    new_start = _to_naive_utc(payload.start_time)
    if not new_start or new_start <= now:
        raise HTTPException(status_code=400, detail="Target date and time must be in the future")

    if payload.end_time is not None:
        new_end = _to_naive_utc(payload.end_time)
    elif event.end_time and event.start_time:
        new_end = new_start + (event.end_time - event.start_time)
    else:
        new_end = None

    event.start_time = new_start
    event.end_time = new_end
    event.updated_at = now

    await db.commit()
    await db.refresh(event)

    await _notify_calendar_sync(
        event.tenant_id,
        "EVENT_UPDATED",
        {"event_id": str(event.id), "title": event.title, "action": "MOVED"},
    )

    return {
        "status": "success",
        "event_id": str(event.id),
        "start_time": event.start_time.isoformat(),
        "end_time": event.end_time.isoformat() if event.end_time else None,
    }


@router.post("/entries/{entry_id}/rsvp")
async def rsvp_planned_meeting(
    entry_id: uuid.UUID,
    payload: CalendarMeetingRSVPRequest,
    current_user: User = Depends(get_current_user),
    db: AsyncSession = Depends(get_db),
):
    entry = (await db.execute(select(CalendarEntry).where(CalendarEntry.id == entry_id))).scalar_one_or_none()
    if not entry:
        raise HTTPException(status_code=404, detail="Calendar entry not found")

    if _role_str(current_user) != "SUPER_ADMIN" and entry.tenant_id != current_user.tenant_id:
        raise HTTPException(status_code=403, detail="Forbidden")

    responses = dict(entry.attendee_responses or {})
    responses[str(current_user.id).lower()] = payload.status
    entry.attendee_responses = responses
    entry.updated_at = datetime.utcnow().replace(tzinfo=None)

    await db.commit()

    await _notify_calendar_sync(
        entry.tenant_id,
        "CALENDAR_UPDATED",
        {"entry_id": str(entry.id), "action": "RSVP"},
    )

    return {"status": "success", "rsvp": payload.status}


@router.delete("/entries/{entry_id}")
async def delete_calendar_entry(
    entry_id: uuid.UUID,
    current_user: User = Depends(get_current_user),
    db: AsyncSession = Depends(get_db),
):
    entry = (await db.execute(select(CalendarEntry).where(CalendarEntry.id == entry_id))).scalar_one_or_none()
    if not entry:
        raise HTTPException(status_code=404, detail="Calendar entry not found")

    role = _role_str(current_user)
    is_super = role == "SUPER_ADMIN"
    if not is_super and entry.tenant_id != current_user.tenant_id:
        raise HTTPException(status_code=403, detail="Forbidden")

    is_private_owner = entry.visibility == CalendarVisibility.PRIVATE.value and entry.creator_id == current_user.id
    now = datetime.utcnow().replace(tzinfo=None)
    is_finished = _is_entry_finished(entry.start_time, entry.end_time, bool(entry.all_day), now)

    if is_finished:
        if not is_super and not is_private_owner and role not in PAST_DELETE_AUTHORIZED_ROLES:
            raise HTTPException(
                status_code=403,
                detail="Special authorization (President or Vice President) is required to delete finished meetings",
            )
    else:
        if not is_super and not is_private_owner and role not in CALENDAR_MANAGERS:
            raise HTTPException(
                status_code=403,
                detail="Only authorized officers or planners can delete future planned meetings",
            )

    tenant_id = entry.tenant_id
    is_private = entry.visibility == CalendarVisibility.PRIVATE.value
    await db.delete(entry)
    await db.commit()

    if not is_private:
        await _notify_calendar_sync(
            tenant_id,
            "CALENDAR_UPDATED",
            {"entry_id": str(entry_id), "action": "DELETED"},
        )

    return {"message": "Calendar entry deleted successfully"}


def _ics_escape(text: Optional[str]) -> str:
    if not text:
        return ""
    return (
        text.replace("\\", "\\\\")
        .replace(";", "\\;")
        .replace(",", "\\,")
        .replace("\r\n", "\\n")
        .replace("\n", "\\n")
    )


def _ics_dt(dt: datetime, all_day: bool = False) -> str:
    if all_day:
        return dt.strftime("%Y%m%d")
    return dt.strftime("%Y%m%dT%H%M%SZ")


@router.get("/export.ics")
async def export_club_ics(
    current_user: User = Depends(get_current_user),
    db: AsyncSession = Depends(get_db),
):
    """Exports Club Events and visible Planned Meetings as a standard RFC 5545 .ics calendar file."""
    role = _role_str(current_user)
    is_super = role == "SUPER_ADMIN"
    is_board = role in BOARD_ROLES

    lines = [
        "BEGIN:VCALENDAR",
        "VERSION:2.0",
        "PRODID:-//ChatUp Civiq//Club Calendar//EN",
        "CALSCALE:GREGORIAN",
        "METHOD:PUBLISH",
        "X-WR-CALNAME:ChatUp Club Calendar",
        "X-WR-TIMEZONE:UTC",
    ]

    ev_query = select(Event)
    if not is_super and current_user.tenant_id:
        ev_query = ev_query.where(Event.tenant_id == current_user.tenant_id)
    events = (await db.execute(ev_query.order_by(Event.start_time.asc()))).scalars().all()

    for ev in events:
        end_dt = ev.end_time or (ev.start_time + timedelta(hours=2))
        lines.extend([
            "BEGIN:VEVENT",
            f"UID:event-{ev.id}@chatup.fi",
            f"DTSTAMP:{_ics_dt(datetime.utcnow())}",
            f"DTSTART:{_ics_dt(ev.start_time)}",
            f"DTEND:{_ics_dt(end_dt)}",
            f"SUMMARY:{_ics_escape(ev.title)}",
            f"DESCRIPTION:{_ics_escape(ev.description)}",
            f"LOCATION:{_ics_escape(ev.location)}",
            "END:VEVENT",
        ])

    cal_query = select(CalendarEntry)
    if not is_super and current_user.tenant_id:
        cal_query = cal_query.where(CalendarEntry.tenant_id == current_user.tenant_id)
    entries = (await db.execute(cal_query.order_by(CalendarEntry.start_time.asc()))).scalars().all()

    rrule_map = {
        RecurrenceRule.DAILY.value: "FREQ=DAILY",
        RecurrenceRule.WEEKLY.value: "FREQ=WEEKLY",
        RecurrenceRule.BIWEEKLY.value: "FREQ=WEEKLY;INTERVAL=2",
        RecurrenceRule.MONTHLY.value: "FREQ=MONTHLY",
        RecurrenceRule.YEARLY.value: "FREQ=YEARLY",
    }

    for entry in entries:
        if entry.visibility == CalendarVisibility.PRIVATE.value and entry.creator_id != current_user.id:
            continue
        if entry.visibility == CalendarVisibility.BOARD_ONLY.value and not is_board:
            continue

        end_dt = entry.end_time or (entry.start_time + (timedelta(days=1) if entry.all_day else timedelta(hours=1)))
        lines.extend([
            "BEGIN:VEVENT",
            f"UID:cal-{entry.id}@chatup.fi",
            f"DTSTAMP:{_ics_dt(datetime.utcnow())}",
            f"DTSTART{';VALUE=DATE' if entry.all_day else ''}:{_ics_dt(entry.start_time, entry.all_day)}",
            f"DTEND{';VALUE=DATE' if entry.all_day else ''}:{_ics_dt(end_dt, entry.all_day)}",
            f"SUMMARY:{_ics_escape(entry.title)}",
            f"DESCRIPTION:{_ics_escape(entry.description)}",
            f"LOCATION:{_ics_escape(entry.location)}",
        ])
        rrule = rrule_map.get((entry.recurrence_rule or "NONE").upper())
        if rrule:
            if entry.recurrence_until:
                rrule += f";UNTIL={_ics_dt(entry.recurrence_until)}"
            elif entry.recurrence_count:
                rrule += f";COUNT={entry.recurrence_count}"
            lines.append(f"RRULE:{rrule}")
        lines.append("END:VEVENT")

    lines.append("END:VCALENDAR")
    ics_body = "\r\n".join(lines)

    return Response(
        content=ics_body,
        media_type="text/calendar; charset=utf-8",
        headers={"Content-Disposition": 'attachment; filename="chatup-club-calendar.ics"'},
    )