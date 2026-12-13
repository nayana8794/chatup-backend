# chatup/backend/app/models/calendar_entry.py
import uuid
from datetime import datetime
from sqlalchemy import Column, String, Text, DateTime, ForeignKey, Boolean, Integer
from sqlalchemy.dialects.postgresql import UUID, JSONB
from sqlalchemy.orm import relationship
from app.core.database import Base


class CalendarEntry(Base):
    __tablename__ = "calendar_entries"

    id = Column(UUID(as_uuid=True), primary_key=True, default=uuid.uuid4, index=True)
    tenant_id = Column(
        UUID(as_uuid=True),
        ForeignKey("tenants.id", ondelete="CASCADE"),
        nullable=False,
        index=True,
    )
    creator_id = Column(
        UUID(as_uuid=True),
        ForeignKey("users.id", ondelete="SET NULL"),
        nullable=True,
    )

    title = Column(String(255), nullable=False)
    description = Column(Text, nullable=True)

    # Categories: PLANNED_MEETING, BOARD_MEETING, COMMITTEE_MEETING, GENERAL_ASSEMBLY, TASK_DEADLINE, REMINDER, CLUB_HOLIDAY
    entry_category = Column(String(50), default="PLANNED_MEETING", nullable=False)

    # Stored strictly as naive UTC datetimes for asyncpg compatibility
    start_time = Column(DateTime, nullable=False, index=True)
    end_time = Column(DateTime, nullable=True)
    all_day = Column(Boolean, default=False, nullable=False)

    location = Column(String(255), nullable=True)
    is_online = Column(Boolean, default=False, nullable=False)
    meeting_link = Column(String(500), nullable=True)
    use_builtin_video = Column(Boolean, default=False, nullable=False)
    video_room_id = Column(String(150), nullable=True)

    # Google Calendar style styling & confidentiality
    color_hex = Column(String(20), nullable=True)
    # Visibility: CLUB_ALL, BOARD_ONLY, PRIVATE
    visibility = Column(String(30), default="CLUB_ALL", nullable=False)

    # Recurrence rules: NONE, DAILY, WEEKLY, BIWEEKLY, MONTHLY, YEARLY
    recurrence_rule = Column(String(30), default="NONE", nullable=False)
    recurrence_until = Column(DateTime, nullable=True)
    recurrence_count = Column(Integer, nullable=True)

    # Reminders in minutes before start, e.g. [15, 60, 1440]
    reminders_minutes = Column(JSONB, default=list, nullable=False)

    # Optional invited members & RSVP responses for planned meetings
    attendee_user_ids = Column(JSONB, default=list, nullable=False)
    attendee_responses = Column(JSONB, default=dict, nullable=False)

    # Optional cross-links to existing Event or MeetingMinute records
    linked_event_id = Column(
        UUID(as_uuid=True),
        ForeignKey("events.id", ondelete="SET NULL"),
        nullable=True,
    )
    linked_minute_id = Column(
        UUID(as_uuid=True),
        ForeignKey("meeting_minutes.id", ondelete="SET NULL"),
        nullable=True,
    )

    # Status: CONFIRMED, TENTATIVE, CANCELLED
    status = Column(String(30), default="CONFIRMED", nullable=False)

    created_at = Column(DateTime, default=datetime.utcnow, nullable=False)
    updated_at = Column(DateTime, default=datetime.utcnow, onupdate=datetime.utcnow, nullable=False)

    # Relationships
    tenant = relationship("Tenant")
    creator = relationship("User")


class EventCallConfig(Base):
    __tablename__ = "event_call_configs"

    event_id = Column(
        UUID(as_uuid=True),
        ForeignKey("events.id", ondelete="CASCADE"),
        primary_key=True,
    )
    tenant_id = Column(
        UUID(as_uuid=True),
        ForeignKey("tenants.id", ondelete="CASCADE"),
        nullable=False,
        index=True,
    )
    use_builtin_video = Column(Boolean, default=False, nullable=False)
    video_room_id = Column(String(150), nullable=True)
    invited_user_ids = Column(JSONB, default=list, nullable=False)
    updated_at = Column(DateTime, default=datetime.utcnow, onupdate=datetime.utcnow, nullable=False)