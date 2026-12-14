# chatup/backend/app/models/platform.py
import uuid
from datetime import datetime
from sqlalchemy import Column, String, Text, DateTime, Integer
from sqlalchemy.dialects.postgresql import UUID, JSONB
from app.core.database import Base


class PlatformSetting(Base):
    __tablename__ = "platform_settings"

    key = Column(String(100), primary_key=True, index=True)
    value_json = Column(JSONB, default=dict, nullable=False)
    updated_at = Column(DateTime, default=datetime.utcnow, onupdate=datetime.utcnow, nullable=False)


class PilotInquiry(Base):
    __tablename__ = "pilot_inquiries"

    id = Column(UUID(as_uuid=True), primary_key=True, default=uuid.uuid4, index=True)
    org_name = Column(String(255), nullable=False)
    country_district = Column(String(255), nullable=True)
    contact_name = Column(String(255), nullable=False)
    contact_email = Column(String(255), nullable=False, index=True)
    contact_phone = Column(String(100), nullable=True)
    estimated_members = Column(Integer, default=45, nullable=False)
    selected_plan = Column(String(150), nullable=True)
    # Status: NEW, CONTACTED, CONVERTED, ARCHIVED
    status = Column(String(30), default="NEW", nullable=False, index=True)
    notes = Column(Text, nullable=True)
    created_at = Column(DateTime, default=datetime.utcnow, nullable=False, index=True)
    updated_at = Column(DateTime, default=datetime.utcnow, onupdate=datetime.utcnow, nullable=False)