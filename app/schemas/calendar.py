# chatup/backend/app/schemas/calendar.py
import uuid
import enum
from typing import Optional, List, Dict, Any, Literal
from datetime import datetime
from pydantic import BaseModel, Field


class CalendarEntryCategory(str, enum.Enum):
    PLANNED_MEETING = "PLANNED_MEETING"
    BOARD_MEETING = "BOARD_MEETING"
    COMMITTEE_MEETING = "COMMITTEE_MEETING"
    GENERAL_ASSEMBLY = "GENERAL_ASSEMBLY"
    TASK_DEADLINE = "TASK_DEADLINE"
    REMINDER = "REMINDER"
    CLUB_HOLIDAY = "CLUB_HOLIDAY"


class CalendarVisibility(str, enum.Enum):
    CLUB_ALL = "CLUB_ALL"
    BOARD_ONLY = "BOARD_ONLY"
    PRIVATE = "PRIVATE"


class RecurrenceRule(str, enum.Enum):
    NONE = "NONE"
    DAILY = "DAILY"
    WEEKLY = "WEEKLY"
    BIWEEKLY = "BIWEEKLY"
    MONTHLY = "MONTHLY"
    YEARLY = "YEARLY"


class CalendarEntryStatus(str, enum.Enum):
    CONFIRMED = "CONFIRMED"
    TENTATIVE = "TENTATIVE"
    CANCELLED = "CANCELLED"


class CalendarSourceType(str, enum.Enum):
    EVENT = "EVENT"
    PLANNED_MEETING = "PLANNED_MEETING"
    PROPOSAL = "PROPOSAL"
    MEETING_MINUTE = "MEETING_MINUTE"


class CalendarEntryCreateRequest(BaseModel):
    title: str = Field(..., min_length=1, max_length=255)
    description: Optional[str] = None
    entry_category: CalendarEntryCategory = CalendarEntryCategory.PLANNED_MEETING
    start_time: datetime
    end_time: Optional[datetime] = None
    all_day: bool = False
    location: Optional[str] = None
    is_online: bool = False
    meeting_link: Optional[str] = None
    use_builtin_video: bool = False
    video_room_id: Optional[str] = None
    color_hex: Optional[str] = None
    visibility: CalendarVisibility = CalendarVisibility.CLUB_ALL
    recurrence_rule: RecurrenceRule = RecurrenceRule.NONE
    recurrence_until: Optional[datetime] = None
    recurrence_count: Optional[int] = Field(default=None, ge=1, le=100)
    reminders_minutes: List[int] = Field(default_factory=lambda: [30])
    attendee_user_ids: List[str] = Field(default_factory=list)
    linked_event_id: Optional[uuid.UUID] = None
    linked_minute_id: Optional[uuid.UUID] = None
    status: CalendarEntryStatus = CalendarEntryStatus.CONFIRMED


class CalendarEntryUpdateRequest(BaseModel):
    title: Optional[str] = Field(default=None, min_length=1, max_length=255)
    description: Optional[str] = None
    entry_category: Optional[CalendarEntryCategory] = None
    start_time: Optional[datetime] = None
    end_time: Optional[datetime] = None
    all_day: Optional[bool] = None
    location: Optional[str] = None
    is_online: Optional[bool] = None
    meeting_link: Optional[str] = None
    use_builtin_video: Optional[bool] = None
    video_room_id: Optional[str] = None
    color_hex: Optional[str] = None
    visibility: Optional[CalendarVisibility] = None
    recurrence_rule: Optional[RecurrenceRule] = None
    recurrence_until: Optional[datetime] = None
    recurrence_count: Optional[int] = Field(default=None, ge=1, le=100)
    reminders_minutes: Optional[List[int]] = None
    attendee_user_ids: Optional[List[str]] = None
    linked_event_id: Optional[uuid.UUID] = None
    linked_minute_id: Optional[uuid.UUID] = None
    status: Optional[CalendarEntryStatus] = None


class CalendarMoveRequest(BaseModel):
    start_time: datetime
    end_time: Optional[datetime] = None
    all_day: Optional[bool] = None


class CalendarMeetingRSVPRequest(BaseModel):
    status: Literal["GOING", "MAYBE", "DECLINED"]


class EventCallConfigRequest(BaseModel):
    use_builtin_video: bool = False
    video_room_id: Optional[str] = None
    invited_user_ids: List[str] = Field(default_factory=list)


class EventCallConfigResponse(BaseModel):
    event_id: uuid.UUID
    use_builtin_video: bool = False
    video_room_id: Optional[str] = None
    invited_user_ids: List[str] = []

    class Config:
        from_attributes = True


class CalendarEntryResponse(BaseModel):
    id: uuid.UUID
    tenant_id: uuid.UUID
    creator_id: Optional[uuid.UUID] = None
    creator_name: Optional[str] = None
    title: str
    description: Optional[str] = None
    entry_category: str
    start_time: datetime
    end_time: Optional[datetime] = None
    all_day: bool = False
    location: Optional[str] = None
    is_online: bool = False
    meeting_link: Optional[str] = None
    use_builtin_video: bool = False
    video_room_id: Optional[str] = None
    color_hex: Optional[str] = None
    visibility: str = "CLUB_ALL"
    recurrence_rule: str = "NONE"
    recurrence_until: Optional[datetime] = None
    recurrence_count: Optional[int] = None
    reminders_minutes: List[int] = []
    attendee_user_ids: List[str] = []
    attendee_responses: Dict[str, str] = {}
    linked_event_id: Optional[uuid.UUID] = None
    linked_minute_id: Optional[uuid.UUID] = None
    status: str = "CONFIRMED"
    created_at: datetime
    updated_at: datetime

    class Config:
        from_attributes = True


class CalendarUnifiedItem(BaseModel):
    id: str
    source_id: str
    source_type: CalendarSourceType
    title: str
    description: Optional[str] = None
    category: str
    start_time: datetime
    end_time: Optional[datetime] = None
    all_day: bool = False
    color_hex: str
    location: Optional[str] = None
    is_online: bool = False
    meeting_link: Optional[str] = None
    use_builtin_video: bool = False
    video_room_id: Optional[str] = None
    visibility: str = "CLUB_ALL"
    recurrence_rule: str = "NONE"
    recurrence_until: Optional[datetime] = None
    recurrence_count: Optional[int] = None
    is_recurring_instance: bool = False
    reminders_minutes: List[int] = []
    attendee_user_ids: List[str] = []
    status: str = "CONFIRMED"
    organizer_name: Optional[str] = None

    # Event-specific interactive fields
    allows_guests: bool = False
    duty_shifts: List[Dict[str, Any]] = []
    going_count: int = 0
    maybe_count: int = 0
    declined_count: int = 0
    total_guests_count: int = 0
    my_rsvp: Optional[str] = None
    my_guest_count: int = 0
    my_duty_shift_id: Optional[str] = None

    # Proposal-specific fields
    endorsed_count: int = 0
    estimated_budget: Optional[float] = None

    # MOM-specific fields
    linked_minute_id: Optional[str] = None

    # Permission flags for UI
    can_edit: bool = False
    can_move: bool = False
    can_delete: bool = False