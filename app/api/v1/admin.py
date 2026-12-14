# chatup/backend/app/api/v1/admin.py
import re
import uuid
from datetime import datetime, timedelta
from typing import List, Optional, Literal
from pydantic import BaseModel, EmailStr, Field
from fastapi import (
    APIRouter,
    BackgroundTasks,
    Depends,
    HTTPException,
    status,
    Query,
    UploadFile,
    File,
)
from sqlalchemy.ext.asyncio import AsyncSession
from sqlalchemy import select, func, or_, and_
from sqlalchemy.orm.attributes import flag_modified
import cloudinary
import cloudinary.uploader

from app.core.database import get_db
from app.core.deps import get_current_user
from app.core.email_service import send_pilot_inquiry_email
from app.core.security import get_password_hash, generate_temporary_password
from app.core.ws_manager import manager
from app.models.platform import PlatformSetting, PilotInquiry
from app.models.tenant import Tenant
from app.models.user import User, UserRole
from app.schemas.tenant import (
    ClubCreateRequest,
    ClubUpdateRequest,
    ClubResponse,
    ClubFeatures,
    ClubSubscriptionUpdate,
    CredentialsInfo,
    ClubPresidentInfo,
    ClubGovernorInfo,
    ClubPresidentUpdate,
    AssignPresidentRequest,
    AssignPresidentResponse,
)

router = APIRouter(prefix="/admin", tags=["Super Admin Console"])

PRICING_SETTING_KEY = "pricing_config"


def extract_district_code(district_str: Optional[str]) -> str:
    if not district_str:
        return ""
    match = re.search(r"(\d{3}-[A-Za-z]+)", district_str)
    if match:
        return match.group(1).upper()
    clean = re.sub(r"\(.*?\)", "", district_str)
    return clean.replace("Lions", "").replace("District", "").strip().lower()


class PlatformPricingSettings(BaseModel):
    per_member_monthly_eur: float = 0.86
    per_member_yearly_eur: float = 8.60
    club_executive_monthly_eur: float = 49.0
    club_executive_yearly_eur: float = 490.0
    association_pro_monthly_eur: float = 79.0
    association_pro_yearly_eur: float = 790.0
    district_bundle_yearly_eur: float = 320.0
    one_time_setup_fee_eur: float = 0.0
    waive_setup_fee_on_yearly: bool = True
    default_trial_days: int = 60
    default_member_quota: int = 75
    sepa_iban: str = "FI21 1234 5600 0007 85"
    sepa_bic: str = "NDEAFIHH"
    platform_currency: str = "EUR"
    pilot_notification_email: str = ""
    # New Database-backed Email Gateway Settings
    resend_api_key: str = ""
    smtp_host: str = ""
    smtp_port: int = 587
    smtp_user: str = ""
    smtp_password: str = ""
    smtp_from_email: str = ""
    smtp_use_tls: bool = True


class PublicPricingResponse(BaseModel):
    per_member_monthly_eur: float
    per_member_yearly_eur: float
    club_executive_monthly_eur: float
    club_executive_yearly_eur: float
    association_pro_monthly_eur: float
    association_pro_yearly_eur: float
    district_bundle_yearly_eur: float
    one_time_setup_fee_eur: float
    waive_setup_fee_on_yearly: bool
    default_trial_days: int


class PilotInquiryCreateRequest(BaseModel):
    org_name: str = Field(..., min_length=1, max_length=255)
    country_district: Optional[str] = None
    contact_name: str = Field(..., min_length=1, max_length=255)
    contact_email: EmailStr
    contact_phone: Optional[str] = None
    estimated_members: int = Field(default=45, ge=1, le=5000)
    selected_plan: Optional[str] = None


class PilotInquiryUpdateRequest(BaseModel):
    status: Optional[Literal["NEW", "CONTACTED", "CONVERTED", "ARCHIVED"]] = None
    notes: Optional[str] = None


class PilotInquiryResponse(BaseModel):
    id: uuid.UUID
    org_name: str
    country_district: Optional[str] = None
    contact_name: str
    contact_email: str
    contact_phone: Optional[str] = None
    estimated_members: int
    selected_plan: Optional[str] = None
    status: str
    notes: Optional[str] = None
    created_at: datetime
    updated_at: datetime

    class Config:
        from_attributes = True


# Singleton kept in sync with Neon PostgreSQL so modules like members.py always read live values
global_platform_settings = PlatformPricingSettings()


def _apply_settings_in_place(data: dict) -> PlatformPricingSettings:
    validated = PlatformPricingSettings(**data)
    for field_name, field_val in validated.model_dump().items():
        setattr(global_platform_settings, field_name, field_val)
    return global_platform_settings


async def load_platform_settings_from_db(db: AsyncSession) -> PlatformPricingSettings:
    try:
        row = (
            await db.execute(
                select(PlatformSetting).where(PlatformSetting.key == PRICING_SETTING_KEY)
            )
        ).scalar_one_or_none()
        if row and isinstance(row.value_json, dict):
            return _apply_settings_in_place(row.value_json)
    except Exception:
        pass
    return global_platform_settings


async def save_platform_settings_to_db(
    db: AsyncSession, payload: PlatformPricingSettings
) -> PlatformPricingSettings:
    now = datetime.utcnow().replace(tzinfo=None)
    data = payload.model_dump()
    row = (
        await db.execute(
            select(PlatformSetting).where(PlatformSetting.key == PRICING_SETTING_KEY)
        )
    ).scalar_one_or_none()

    if row:
        row.value_json = data
        flag_modified(row, "value_json")
        row.updated_at = now
    else:
        row = PlatformSetting(
            key=PRICING_SETTING_KEY,
            value_json=data,
            updated_at=now,
        )
        db.add(row)

    await db.commit()
    return _apply_settings_in_place(data)


def calculate_club_annual_value(features: dict, member_count: int) -> float:
    """Calculates annualized revenue (ARR) contribution in EUR using dynamic platform pricing."""
    if not features:
        return 0.0
    status_val = features.get("subscription_status", "TRIAL")
    if status_val not in ["ACTIVE", "PAST_DUE"]:
        return 0.0
    if features.get("custom_price_eur") is not None:
        base = float(features["custom_price_eur"])
        return base * 12 if features.get("billing_cycle") == "MONTHLY" else base

    plan = features.get("plan_type", "CLUB_EXECUTIVE")
    cycle = features.get("billing_cycle", "YEARLY")
    seats = max(5, member_count)

    if plan == "FLEX_PER_PERSON":
        return seats * global_platform_settings.per_member_yearly_eur if cycle == "YEARLY" else seats * global_platform_settings.per_member_monthly_eur * 12
    elif plan == "CLUB_EXECUTIVE":
        return global_platform_settings.club_executive_yearly_eur if cycle == "YEARLY" else global_platform_settings.club_executive_monthly_eur * 12
    elif plan == "ASSOCIATION_PRO":
        return global_platform_settings.association_pro_yearly_eur if cycle == "YEARLY" else global_platform_settings.association_pro_monthly_eur * 12
    elif plan == "DISTRICT_BUNDLE":
        return global_platform_settings.district_bundle_yearly_eur
    return global_platform_settings.club_executive_yearly_eur


async def verify_super_admin(current_user: User = Depends(get_current_user)) -> User:
    if current_user.role != UserRole.SUPER_ADMIN:
        raise HTTPException(
            status_code=status.HTTP_403_FORBIDDEN,
            detail="Super Admin privileges are required to access this resource",
        )
    return current_user


async def verify_admin_or_governor(current_user: User = Depends(get_current_user)) -> User:
    if current_user.role not in [UserRole.SUPER_ADMIN, UserRole.DISTRICT_GOVERNOR]:
        raise HTTPException(
            status_code=status.HTTP_403_FORBIDDEN,
            detail="Super Admin or District Governor privileges are required",
        )
    return current_user


async def notify_platform():
    try:
        await manager.broadcast_global({"type": "PLATFORM_UPDATE"})
    except Exception:
        pass


class GovernorClubBrief(BaseModel):
    id: uuid.UUID
    name: str
    slug: str
    member_count: int = 0
    president_name: Optional[str] = None
    president_email: Optional[str] = None


class GovernorCreateRequest(BaseModel):
    full_name: str
    email: EmailStr
    phone_number: Optional[str] = None
    district: str


class GovernorUpdateRequest(BaseModel):
    full_name: Optional[str] = None
    email: Optional[EmailStr] = None
    phone_number: Optional[str] = None
    district: Optional[str] = None


class GovernorResponse(BaseModel):
    id: uuid.UUID
    full_name: str
    email: str
    phone_number: Optional[str] = None
    district: str
    is_active: bool
    created_at: datetime
    total_clubs: int = 0
    total_members: int = 0
    clubs: List[GovernorClubBrief] = []


class ClubBrandingUpdate(BaseModel):
    primary_color: Optional[str] = "#002F6C"
    secondary_color: Optional[str] = "#F2A900"
    logo_url: Optional[str] = None


class RecordClubPaymentRequest(BaseModel):
    amount_eur: float
    reference_number: Optional[str] = None
    notes: Optional[str] = None


# ================= GLOBAL PLATFORM PRICING SETTINGS (DB PERSISTENT) =================
@router.get("/public-pricing", response_model=PublicPricingResponse)
async def get_public_pricing(db: AsyncSession = Depends(get_db)):
    """Public read-only pricing endpoint for the commercial landing website (loaded from PostgreSQL)."""
    cfg = await load_platform_settings_from_db(db)
    return PublicPricingResponse(
        per_member_monthly_eur=cfg.per_member_monthly_eur,
        per_member_yearly_eur=cfg.per_member_yearly_eur,
        club_executive_monthly_eur=cfg.club_executive_monthly_eur,
        club_executive_yearly_eur=cfg.club_executive_yearly_eur,
        association_pro_monthly_eur=cfg.association_pro_monthly_eur,
        association_pro_yearly_eur=cfg.association_pro_yearly_eur,
        district_bundle_yearly_eur=cfg.district_bundle_yearly_eur,
        one_time_setup_fee_eur=cfg.one_time_setup_fee_eur,
        waive_setup_fee_on_yearly=cfg.waive_setup_fee_on_yearly,
        default_trial_days=cfg.default_trial_days,
    )


@router.get("/pricing-config", response_model=PlatformPricingSettings)
async def get_platform_pricing_settings(
    _: User = Depends(verify_super_admin),
    db: AsyncSession = Depends(get_db),
):
    """Retrieves global SaaS subscription pricing, notification email, and billing defaults."""
    return await load_platform_settings_from_db(db)


@router.put("/pricing-config", response_model=PlatformPricingSettings)
async def update_platform_pricing_settings(
    payload: PlatformPricingSettings,
    _: User = Depends(verify_super_admin),
    db: AsyncSession = Depends(get_db),
):
    """Persists global platform pricing and notification email in PostgreSQL and syncs live."""
    saved = await save_platform_settings_to_db(db, payload)
    await notify_platform()
    return saved


# ================= FREE PILOT INQUIRIES (PUBLIC SUBMIT + SUPER ADMIN INBOX) =================
@router.post("/pilot-inquiries", response_model=PilotInquiryResponse)
async def submit_pilot_inquiry(
    payload: PilotInquiryCreateRequest,
    background_tasks: BackgroundTasks,
    db: AsyncSession = Depends(get_db),
):
    """Public endpoint called by chatup.fi landing page when a visitor requests a free pilot."""
    now = datetime.utcnow().replace(tzinfo=None)
    inquiry = PilotInquiry(
        id=uuid.uuid4(),
        org_name=payload.org_name.strip(),
        country_district=payload.country_district.strip() if payload.country_district else None,
        contact_name=payload.contact_name.strip(),
        contact_email=payload.contact_email.lower().strip(),
        contact_phone=payload.contact_phone.strip() if payload.contact_phone else None,
        estimated_members=payload.estimated_members,
        selected_plan=payload.selected_plan.strip() if payload.selected_plan else None,
        status="NEW",
        created_at=now,
        updated_at=now,
    )
    db.add(inquiry)
    await db.commit()
    await db.refresh(inquiry)

    cfg = await load_platform_settings_from_db(db)
    if cfg.pilot_notification_email:
        background_tasks.add_task(
            send_pilot_inquiry_email,
            recipient_email=cfg.pilot_notification_email,
            org_name=inquiry.org_name,
            country_district=inquiry.country_district,
            contact_name=inquiry.contact_name,
            contact_email=inquiry.contact_email,
            contact_phone=inquiry.contact_phone,
            estimated_members=inquiry.estimated_members,
            selected_plan=inquiry.selected_plan,
        )

    try:
        await manager.broadcast_to_tenant(
            "platform_admin_channel",
            {
                "type": "PILOT_INQUIRY_CREATED",
                "inquiry_id": str(inquiry.id),
                "org_name": inquiry.org_name,
            },
        )
        await notify_platform()
    except Exception:
        pass

    return inquiry


@router.get("/pilot-inquiries", response_model=List[PilotInquiryResponse])
async def list_pilot_inquiries(
    _: User = Depends(verify_super_admin),
    db: AsyncSession = Depends(get_db),
):
    """Lists all free pilot inquiries for Super Admin review."""
    rows = (
        await db.execute(select(PilotInquiry).order_by(PilotInquiry.created_at.desc()))
    ).scalars().all()
    return rows


@router.patch("/pilot-inquiries/{inquiry_id}", response_model=PilotInquiryResponse)
async def update_pilot_inquiry(
    inquiry_id: uuid.UUID,
    payload: PilotInquiryUpdateRequest,
    _: User = Depends(verify_super_admin),
    db: AsyncSession = Depends(get_db),
):
    inquiry = (
        await db.execute(select(PilotInquiry).where(PilotInquiry.id == inquiry_id))
    ).scalar_one_or_none()
    if not inquiry:
        raise HTTPException(status_code=404, detail="Pilot inquiry not found")

    if payload.status is not None:
        inquiry.status = payload.status
    if payload.notes is not None:
        inquiry.notes = payload.notes.strip() if payload.notes else None
    inquiry.updated_at = datetime.utcnow().replace(tzinfo=None)

    await db.commit()
    await db.refresh(inquiry)
    await notify_platform()
    return inquiry


@router.delete("/pilot-inquiries/{inquiry_id}")
async def delete_pilot_inquiry(
    inquiry_id: uuid.UUID,
    _: User = Depends(verify_super_admin),
    db: AsyncSession = Depends(get_db),
):
    inquiry = (
        await db.execute(select(PilotInquiry).where(PilotInquiry.id == inquiry_id))
    ).scalar_one_or_none()
    if not inquiry:
        raise HTTPException(status_code=404, detail="Pilot inquiry not found")

    await db.delete(inquiry)
    await db.commit()
    await notify_platform()
    return {"status": "success", "message": "Pilot inquiry deleted"}


@router.get("/stats")
async def get_platform_telemetry(
    _: User = Depends(verify_super_admin),
    db: AsyncSession = Depends(get_db),
):
    await load_platform_settings_from_db(db)

    total_clubs = (await db.execute(select(func.count(Tenant.id)))).scalar_one() or 0
    active_clubs = (
        await db.execute(select(func.count(Tenant.id)).where(Tenant.is_active == True))
    ).scalar_one() or 0

    total_members = (
        await db.execute(
            select(func.count(User.id)).where(
                and_(
                    User.role != UserRole.SUPER_ADMIN,
                    User.role != UserRole.DISTRICT_GOVERNOR,
                )
            )
        )
    ).scalar_one() or 0

    total_presidents = (
        await db.execute(select(func.count(User.id)).where(User.role == UserRole.PRESIDENT))
    ).scalar_one() or 0

    total_governors = (
        await db.execute(select(func.count(User.id)).where(User.role == UserRole.DISTRICT_GOVERNOR))
    ).scalar_one() or 0

    new_pilot_inquiries = 0
    try:
        new_pilot_inquiries = (
            await db.execute(
                select(func.count(PilotInquiry.id)).where(PilotInquiry.status == "NEW")
            )
        ).scalar_one() or 0
    except Exception:
        new_pilot_inquiries = 0

    all_tenants = (await db.execute(select(Tenant))).scalars().all()
    counts_res = await db.execute(
        select(User.tenant_id, func.count(User.id)).group_by(User.tenant_id)
    )
    counts_map = dict(counts_res.all())

    estimated_arr_eur = 0.0
    trial_clubs = 0
    paid_clubs = 0

    for t in all_tenants:
        f = t.features or {}
        st = f.get("subscription_status", "TRIAL")
        if st == "TRIAL":
            trial_clubs += 1
        elif st == "ACTIVE":
            paid_clubs += 1
        estimated_arr_eur += calculate_club_annual_value(f, counts_map.get(t.id, 0))

    return {
        "total_clubs": total_clubs,
        "active_clubs": active_clubs,
        "suspended_clubs": total_clubs - active_clubs,
        "total_members": total_members,
        "total_presidents": total_presidents,
        "total_governors": total_governors,
        "new_pilot_inquiries": new_pilot_inquiries,
        "estimated_arr_eur": round(estimated_arr_eur, 2),
        "trial_clubs": trial_clubs,
        "paid_clubs": paid_clubs,
        "subscription_health": "100%",
        "system_status": "Healthy",
    }


# ================= DISTRICT GOVERNORS MANAGEMENT =================
@router.get("/governors", response_model=List[GovernorResponse])
async def list_district_governors(
    _: User = Depends(verify_super_admin),
    db: AsyncSession = Depends(get_db),
):
    query = (
        select(User)
        .where(User.role == UserRole.DISTRICT_GOVERNOR)
        .order_by(User.full_name.asc())
    )
    result = await db.execute(query)
    governors = result.scalars().all()

    all_clubs = (await db.execute(select(Tenant))).scalars().all()
    all_presidents = (
        await db.execute(select(User).where(User.role == UserRole.PRESIDENT))
    ).scalars().all()
    presidents_map = {p.tenant_id: p for p in all_presidents}

    counts_res = await db.execute(
        select(User.tenant_id, func.count(User.id)).group_by(User.tenant_id)
    )
    counts_map = dict(counts_res.all())

    response_list = []
    for g in governors:
        g_code = extract_district_code(g.district)
        matched_clubs = []
        g_total_members = 0

        for c in all_clubs:
            c_org = (c.features or {}).get("org_type", "LIONS")
            if c_org == "STANDALONE":
                continue
            c_code = extract_district_code(c.district)
            if (g_code and c_code and g_code == c_code) or (c.district == g.district):
                m_count = counts_map.get(c.id, 0)
                g_total_members += m_count
                pres = presidents_map.get(c.id)
                matched_clubs.append(
                    GovernorClubBrief(
                        id=c.id,
                        name=c.name,
                        slug=c.slug,
                        member_count=m_count,
                        president_name=pres.full_name if pres else None,
                        president_email=pres.email if pres else None,
                    )
                )

        response_list.append(
            GovernorResponse(
                id=g.id,
                full_name=g.full_name,
                email=g.email,
                phone_number=g.phone_number,
                district=g.district or "Unassigned District",
                is_active=g.is_active,
                created_at=g.created_at,
                total_clubs=len(matched_clubs),
                total_members=g_total_members,
                clubs=matched_clubs,
            )
        )
    return response_list


@router.post("/governors", response_model=AssignPresidentResponse)
async def create_district_governor(
    payload: GovernorCreateRequest,
    _: User = Depends(verify_super_admin),
    db: AsyncSession = Depends(get_db),
):
    existing = (
        await db.execute(select(User).where(User.email == payload.email.lower().strip()))
    ).scalar_one_or_none()
    if existing:
        raise HTTPException(status_code=400, detail="A user with this email address already exists")

    temp_pwd = generate_temporary_password()
    now = datetime.utcnow().replace(tzinfo=None)
    governor = User(
        id=uuid.uuid4(),
        tenant_id=None,
        full_name=payload.full_name.strip(),
        email=payload.email.lower().strip(),
        phone_number=payload.phone_number.strip() if payload.phone_number else None,
        hashed_password=get_password_hash(temp_pwd),
        role=UserRole.DISTRICT_GOVERNOR,
        district=payload.district.strip(),
        is_active=True,
        must_change_password=True,
        created_at=now,
        updated_at=now,
    )
    db.add(governor)
    await db.commit()
    await notify_platform()

    return AssignPresidentResponse(
        message=f"District Governor appointed successfully for {payload.district}",
        credentials=CredentialsInfo(
            club_name=payload.district,
            president_name=governor.full_name,
            email=governor.email,
            temp_password=temp_pwd,
        ),
    )


@router.patch("/governors/{governor_id}", response_model=GovernorResponse)
async def update_district_governor(
    governor_id: uuid.UUID,
    payload: GovernorUpdateRequest,
    _: User = Depends(verify_super_admin),
    db: AsyncSession = Depends(get_db),
):
    gov = (
        await db.execute(
            select(User).where(User.id == governor_id, User.role == UserRole.DISTRICT_GOVERNOR)
        )
    ).scalar_one_or_none()
    if not gov:
        raise HTTPException(status_code=404, detail="Governor not found")

    if payload.email and payload.email.lower().strip() != gov.email.lower():
        existing = (
            await db.execute(
                select(User).where(User.email == payload.email.lower().strip(), User.id != governor_id)
            )
        ).scalar_one_or_none()
        if existing:
            raise HTTPException(status_code=400, detail="Email already in use")
        gov.email = payload.email.lower().strip()

    if payload.full_name is not None:
        gov.full_name = payload.full_name.strip()
    if payload.phone_number is not None:
        gov.phone_number = payload.phone_number.strip() if payload.phone_number else None
    if payload.district is not None:
        gov.district = payload.district.strip()

    gov.updated_at = datetime.utcnow().replace(tzinfo=None)
    await db.commit()
    await notify_platform()

    return GovernorResponse(
        id=gov.id,
        full_name=gov.full_name,
        email=gov.email,
        phone_number=gov.phone_number,
        district=gov.district or "Unassigned District",
        is_active=gov.is_active,
        created_at=gov.created_at,
        total_clubs=0,
        total_members=0,
        clubs=[],
    )


@router.post("/governors/{governor_id}/reset-password", response_model=AssignPresidentResponse)
async def reset_governor_password(
    governor_id: uuid.UUID,
    _: User = Depends(verify_super_admin),
    db: AsyncSession = Depends(get_db),
):
    governor = (
        await db.execute(
            select(User).where(User.id == governor_id, User.role == UserRole.DISTRICT_GOVERNOR)
        )
    ).scalar_one_or_none()

    if not governor:
        raise HTTPException(status_code=404, detail="District Governor account not found")

    temp_pwd = generate_temporary_password()
    governor.hashed_password = get_password_hash(temp_pwd)
    governor.must_change_password = True
    governor.updated_at = datetime.utcnow().replace(tzinfo=None)

    await db.commit()

    return AssignPresidentResponse(
        message="Governor temporary credentials regenerated successfully",
        credentials=CredentialsInfo(
            club_name=governor.district or "District Jurisdiction",
            president_name=governor.full_name,
            email=governor.email,
            temp_password=temp_pwd,
        ),
    )


# ================= CLUB WORKSPACES DIRECTORY & MANAGEMENT =================
@router.get("/clubs", response_model=List[ClubResponse])
async def list_all_clubs(
    search: Optional[str] = Query(None),
    status_filter: Optional[str] = Query(None),
    _: User = Depends(verify_super_admin),
    db: AsyncSession = Depends(get_db),
):
    query = (
        select(Tenant, func.count(User.id).label("member_count"))
        .outerjoin(User, Tenant.id == User.tenant_id)
        .group_by(Tenant.id)
        .order_by(Tenant.name.asc())
    )

    if search:
        s = f"%{search.strip().lower()}%"
        query = query.where(
            or_(
                func.lower(Tenant.name).like(s),
                func.lower(Tenant.slug).like(s),
                func.lower(Tenant.district).like(s),
            )
        )

    if status_filter == "active":
        query = query.where(Tenant.is_active == True)
    elif status_filter == "suspended":
        query = query.where(Tenant.is_active == False)

    result = await db.execute(query)

    presidents_res = await db.execute(select(User).where(User.role == UserRole.PRESIDENT))
    presidents = presidents_res.scalars().all()
    presidents_map = {p.tenant_id: p for p in presidents}

    governors_res = await db.execute(
        select(User).where(User.role == UserRole.DISTRICT_GOVERNOR)
    )
    governors = governors_res.scalars().all()

    clubs_data = []
    for tenant, member_count in result.all():
        pres = presidents_map.get(tenant.id)
        pres_info = None
        if pres:
            pres_info = ClubPresidentInfo(
                id=pres.id,
                full_name=pres.full_name,
                email=pres.email,
                phone_number=pres.phone_number,
                is_active=pres.is_active,
            )

        org_type = (tenant.features or {}).get("org_type", "LIONS")
        gov_info = None
        if org_type != "STANDALONE":
            tenant_dist_code = extract_district_code(tenant.district)
            for g in governors:
                g_dist_code = extract_district_code(g.district)
                if (tenant_dist_code and g_dist_code and tenant_dist_code == g_dist_code) or (
                    tenant.district and g.district and tenant.district == g.district
                ):
                    gov_info = ClubGovernorInfo(
                        id=g.id,
                        full_name=g.full_name,
                        email=g.email,
                        phone_number=g.phone_number,
                        district=g.district,
                        is_active=g.is_active,
                    )
                    break

        clubs_data.append(
            ClubResponse(
                id=tenant.id,
                name=tenant.name,
                slug=tenant.slug,
                district=tenant.district,
                is_active=tenant.is_active,
                features=tenant.features or {},
                theme_config=tenant.theme_config or {},
                created_at=tenant.created_at,
                member_count=member_count,
                president=pres_info,
                governor=gov_info,
            )
        )
    return clubs_data


@router.post("/clubs", response_model=ClubResponse)
async def create_new_club(
    club_in: ClubCreateRequest,
    _: User = Depends(verify_super_admin),
    db: AsyncSession = Depends(get_db),
):
    cfg = await load_platform_settings_from_db(db)

    existing_tenant = (
        await db.execute(select(Tenant).where(Tenant.slug == club_in.slug))
    ).scalar_one_or_none()
    if existing_tenant:
        raise HTTPException(
            status_code=400,
            detail=f"Club workspace with identifier '{club_in.slug}' already exists",
        )

    if club_in.president_email:
        existing_user = (
            await db.execute(select(User).where(User.email == club_in.president_email.lower().strip()))
        ).scalar_one_or_none()
        if existing_user:
            raise HTTPException(
                status_code=400,
                detail=f"A user with email '{club_in.president_email}' is already registered",
            )

    now = datetime.utcnow().replace(tzinfo=None)
    trial_end = (now + timedelta(days=cfg.default_trial_days)).isoformat()

    default_features = {
        "video_calls": True,
        "mom_editor": True,
        "social_feed": True,
        "dues_module": True,
        "max_members": cfg.default_member_quota,
        "org_type": "LIONS",
        "organization_header": None,
        "plan_type": "CLUB_EXECUTIVE",
        "billing_cycle": "YEARLY",
        "subscription_status": "TRIAL",
        "trial_ends_at": trial_end,
    }

    features_data = club_in.features.model_dump() if club_in.features else default_features
    if not features_data.get("trial_ends_at"):
        features_data["trial_ends_at"] = trial_end
    if not features_data.get("plan_type"):
        features_data["plan_type"] = "CLUB_EXECUTIVE"
    if not features_data.get("billing_cycle"):
        features_data["billing_cycle"] = "YEARLY"
    if not features_data.get("subscription_status"):
        features_data["subscription_status"] = "TRIAL"
    if not features_data.get("org_type"):
        features_data["org_type"] = "LIONS"

    org_type = features_data.get("org_type", "LIONS")
    resolved_district = club_in.district
    if org_type == "STANDALONE" and not resolved_district:
        resolved_district = "Independent Association"

    new_club = Tenant(
        name=club_in.name.strip(),
        slug=club_in.slug.lower().strip(),
        district=resolved_district,
        features=features_data,
        theme_config={
            "primary_color": "#002F6C",
            "secondary_color": "#F2A900",
            "dark_mode": False,
        },
        created_at=now,
        updated_at=now,
    )
    db.add(new_club)
    await db.flush()

    pres_info = None
    creds_info = None
    m_count = 0

    if club_in.president_name and club_in.president_email:
        temp_pwd = generate_temporary_password()
        president = User(
            id=uuid.uuid4(),
            tenant_id=new_club.id,
            full_name=club_in.president_name.strip(),
            email=club_in.president_email.lower().strip(),
            phone_number=club_in.president_phone.strip() if club_in.president_phone else None,
            hashed_password=get_password_hash(temp_pwd),
            role=UserRole.PRESIDENT,
            district=resolved_district,
            is_active=True,
            must_change_password=True,
            created_at=now,
            updated_at=now,
        )
        db.add(president)
        await db.flush()
        m_count = 1
        pres_info = ClubPresidentInfo.model_validate(president)
        creds_info = CredentialsInfo(
            club_name=new_club.name,
            president_name=president.full_name,
            email=president.email,
            temp_password=temp_pwd,
        )

    await db.commit()
    await db.refresh(new_club)
    await notify_platform()

    return ClubResponse(
        id=new_club.id,
        name=new_club.name,
        slug=new_club.slug,
        district=new_club.district,
        is_active=new_club.is_active,
        features=new_club.features or {},
        theme_config=new_club.theme_config or {},
        created_at=new_club.created_at,
        member_count=m_count,
        president=pres_info,
        governor=None,
        credentials=creds_info,
    )


@router.post("/clubs/{club_id}/initial-president", response_model=AssignPresidentResponse)
async def assign_initial_president(
    club_id: uuid.UUID,
    payload: AssignPresidentRequest,
    current_user: User = Depends(verify_admin_or_governor),
    db: AsyncSession = Depends(get_db),
):
    club = (await db.execute(select(Tenant).where(Tenant.id == club_id))).scalar_one_or_none()
    if not club:
        raise HTTPException(status_code=404, detail="Club not found")

    if current_user.role == UserRole.DISTRICT_GOVERNOR:
        dist_code = extract_district_code(current_user.district)
        club_dist_code = extract_district_code(club.district)
        if dist_code != club_dist_code:
            raise HTTPException(
                status_code=403,
                detail="Governors can only assign presidents within their own district",
            )

    existing_user = (
        await db.execute(select(User).where(User.email == payload.email.lower().strip()))
    ).scalar_one_or_none()
    if existing_user:
        raise HTTPException(
            status_code=400,
            detail=f"A user with email '{payload.email}' is already registered",
        )

    now = datetime.utcnow().replace(tzinfo=None)
    temp_pwd = generate_temporary_password()
    president = User(
        id=uuid.uuid4(),
        tenant_id=club.id,
        full_name=payload.full_name.strip(),
        email=payload.email.lower().strip(),
        phone_number=payload.phone_number.strip() if payload.phone_number else None,
        hashed_password=get_password_hash(temp_pwd),
        role=UserRole.PRESIDENT,
        district=club.district,
        is_active=True,
        must_change_password=True,
        created_at=now,
        updated_at=now,
    )
    db.add(president)
    await db.commit()
    await notify_platform()

    return AssignPresidentResponse(
        message="Club President provisioned successfully",
        credentials=CredentialsInfo(
            club_name=club.name,
            president_name=president.full_name,
            email=president.email,
            temp_password=temp_pwd,
        ),
    )


@router.post("/clubs/{club_id}/reset-president-password", response_model=AssignPresidentResponse)
async def reset_president_password(
    club_id: uuid.UUID,
    _: User = Depends(verify_super_admin),
    db: AsyncSession = Depends(get_db),
):
    club = (await db.execute(select(Tenant).where(Tenant.id == club_id))).scalar_one_or_none()
    if not club:
        raise HTTPException(status_code=404, detail="Club not found")

    president = (
        await db.execute(
            select(User).where(User.tenant_id == club_id, User.role == UserRole.PRESIDENT)
        )
    ).scalar_one_or_none()

    if not president:
        raise HTTPException(
            status_code=404,
            detail="No President account found associated with this club workspace",
        )

    temp_pwd = generate_temporary_password()
    president.hashed_password = get_password_hash(temp_pwd)
    president.must_change_password = True
    president.updated_at = datetime.utcnow().replace(tzinfo=None)

    await db.commit()

    return AssignPresidentResponse(
        message="President temporary credentials generated successfully",
        credentials=CredentialsInfo(
            club_name=club.name,
            president_name=president.full_name,
            email=president.email,
            temp_password=temp_pwd,
        ),
    )


@router.patch("/clubs/{club_id}/president", response_model=ClubPresidentInfo)
async def update_president_details(
    club_id: uuid.UUID,
    payload: ClubPresidentUpdate,
    _: User = Depends(verify_super_admin),
    db: AsyncSession = Depends(get_db),
):
    president = (
        await db.execute(
            select(User).where(User.tenant_id == club_id, User.role == UserRole.PRESIDENT)
        )
    ).scalar_one_or_none()

    if not president:
        raise HTTPException(status_code=404, detail="President account not found")

    if payload.email and payload.email.lower().strip() != president.email.lower():
        existing = (
            await db.execute(
                select(User).where(
                    User.email == payload.email.lower().strip(), User.id != president.id
                )
            )
        ).scalar_one_or_none()
        if existing:
            raise HTTPException(
                status_code=400,
                detail=f"Email address '{payload.email}' is already in use by another user",
            )
        president.email = payload.email.lower().strip()

    if payload.full_name is not None:
        president.full_name = payload.full_name.strip()
    if payload.phone_number is not None:
        president.phone_number = payload.phone_number.strip() if payload.phone_number else None

    president.updated_at = datetime.utcnow().replace(tzinfo=None)
    await db.commit()
    await db.refresh(president)
    await notify_platform()

    return ClubPresidentInfo.model_validate(president)


@router.patch("/clubs/{club_id}/features", response_model=ClubResponse)
async def update_club_features(
    club_id: uuid.UUID,
    features_in: ClubFeatures,
    _: User = Depends(verify_super_admin),
    db: AsyncSession = Depends(get_db),
):
    club = (await db.execute(select(Tenant).where(Tenant.id == club_id))).scalar_one_or_none()
    if not club:
        raise HTTPException(status_code=404, detail="Club not found")

    existing = dict(club.features or {})
    incoming = features_in.model_dump(exclude_none=True)
    existing.update(incoming)

    club.features = existing
    flag_modified(club, "features")
    club.updated_at = datetime.utcnow().replace(tzinfo=None)
    await db.commit()
    await db.refresh(club)
    await notify_platform()

    count = (
        await db.execute(select(func.count(User.id)).where(User.tenant_id == club_id))
    ).scalar_one()

    pres = (
        await db.execute(
            select(User).where(User.tenant_id == club_id, User.role == UserRole.PRESIDENT)
        )
    ).scalar_one_or_none()

    return ClubResponse(
        id=club.id,
        name=club.name,
        slug=club.slug,
        district=club.district,
        is_active=club.is_active,
        features=club.features or {},
        theme_config=club.theme_config or {},
        created_at=club.created_at,
        member_count=count,
        president=ClubPresidentInfo.model_validate(pres) if pres else None,
        governor=None,
    )


# ================= SAAS SUBSCRIPTION & HYBRID BILLING MANAGER =================
@router.patch("/clubs/{club_id}/subscription")
async def update_club_subscription(
    club_id: uuid.UUID,
    payload: ClubSubscriptionUpdate,
    _: User = Depends(verify_super_admin),
    db: AsyncSession = Depends(get_db),
):
    """Configures Hybrid SaaS Plan (Flex Per-Person / Flat Monthly & Yearly / District Bundle) for a club."""
    cfg = await load_platform_settings_from_db(db)
    club = (await db.execute(select(Tenant).where(Tenant.id == club_id))).scalar_one_or_none()
    if not club:
        raise HTTPException(status_code=404, detail="Club workspace not found")

    now = datetime.utcnow().replace(tzinfo=None)
    current_features = dict(club.features or {})

    current_features["plan_type"] = payload.plan_type
    current_features["billing_cycle"] = payload.billing_cycle
    current_features["subscription_status"] = payload.subscription_status
    current_features["max_members"] = payload.max_members

    if payload.custom_price_eur is not None:
        current_features["custom_price_eur"] = payload.custom_price_eur
    else:
        current_features.pop("custom_price_eur", None)

    if payload.subscription_status == "TRIAL":
        days = payload.trial_days if payload.trial_days is not None else cfg.default_trial_days
        current_features["trial_ends_at"] = (now + timedelta(days=days)).isoformat()
    elif payload.subscription_status == "ACTIVE":
        cycle_days = 365 if payload.billing_cycle == "YEARLY" else 30
        current_features["next_billing_date"] = (now + timedelta(days=cycle_days)).isoformat()

    club.features = current_features
    flag_modified(club, "features")
    club.updated_at = now

    await db.commit()
    await db.refresh(club)
    await notify_platform()

    return {"status": "success", "features": club.features}


# ================= CLUB BRANDING & CREST LOGO MANAGEMENT (SUPER ADMIN & GOVERNOR) =================
@router.patch("/clubs/{club_id}/branding")
async def update_club_branding(
    club_id: uuid.UUID,
    payload: ClubBrandingUpdate,
    current_user: User = Depends(verify_admin_or_governor),
    db: AsyncSession = Depends(get_db),
):
    """Updates custom theme colors and branding parameters for a club workspace."""
    club = (await db.execute(select(Tenant).where(Tenant.id == club_id))).scalar_one_or_none()
    if not club:
        raise HTTPException(status_code=404, detail="Club workspace not found")

    if current_user.role == UserRole.DISTRICT_GOVERNOR:
        dist_code = extract_district_code(current_user.district)
        club_dist_code = extract_district_code(club.district)
        if dist_code != club_dist_code:
            raise HTTPException(status_code=403, detail="Governors can only update branding for clubs in their own district")

    current_config = club.theme_config or {}
    if payload.primary_color:
        current_config["primary_color"] = payload.primary_color
    if payload.secondary_color:
        current_config["secondary_color"] = payload.secondary_color
    if payload.logo_url is not None:
        current_config["logo_url"] = payload.logo_url

    club.theme_config = current_config
    flag_modified(club, "theme_config")
    club.updated_at = datetime.utcnow().replace(tzinfo=None)

    await db.commit()
    await db.refresh(club)
    await notify_platform()

    return {
        "status": "success",
        "club_id": club.id,
        "theme_config": club.theme_config,
    }


@router.post("/clubs/{club_id}/upload-crest")
async def upload_club_crest(
    club_id: uuid.UUID,
    file: UploadFile = File(...),
    current_user: User = Depends(verify_admin_or_governor),
    db: AsyncSession = Depends(get_db),
):
    """Uploads the club's official crest/logo to Cloudinary CDN and updates theme config."""
    club = (await db.execute(select(Tenant).where(Tenant.id == club_id))).scalar_one_or_none()
    if not club:
        raise HTTPException(status_code=404, detail="Club workspace not found")

    if current_user.role == UserRole.DISTRICT_GOVERNOR:
        dist_code = extract_district_code(current_user.district)
        club_dist_code = extract_district_code(club.district)
        if dist_code != club_dist_code:
            raise HTTPException(status_code=403, detail="Governors can only upload crests for clubs in their own district")

    if not file.content_type.startswith("image/"):
        raise HTTPException(status_code=400, detail="Only image files (PNG, JPG, SVG) are permitted")

    try:
        content = await file.read()
        upload_result = cloudinary.uploader.upload(
            content,
            folder="chatup_branding",
            public_id=f"crest_{club.slug}",
            overwrite=True,
            resource_type="image",
        )
        logo_url = upload_result.get("secure_url")
    except Exception as e:
        raise HTTPException(status_code=500, detail=f"Cloudinary upload failed: {str(e)}")

    current_config = club.theme_config or {}
    current_config["logo_url"] = logo_url

    club.theme_config = current_config
    flag_modified(club, "theme_config")
    club.updated_at = datetime.utcnow().replace(tzinfo=None)

    await db.commit()
    await db.refresh(club)
    await notify_platform()

    return {
        "status": "success",
        "logo_url": logo_url,
        "theme_config": club.theme_config,
    }


@router.patch("/clubs/{club_id}", response_model=ClubResponse)
async def update_club_status(
    club_id: uuid.UUID,
    club_update: ClubUpdateRequest,
    _: User = Depends(verify_super_admin),
    db: AsyncSession = Depends(get_db),
):
    club = (await db.execute(select(Tenant).where(Tenant.id == club_id))).scalar_one_or_none()
    if not club:
        raise HTTPException(status_code=404, detail="Club not found")

    if club_update.name is not None:
        club.name = club_update.name
    if club_update.district is not None:
        club.district = club_update.district
    if club_update.is_active is not None:
        club.is_active = club_update.is_active

    club.updated_at = datetime.utcnow().replace(tzinfo=None)
    await db.commit()
    await db.refresh(club)
    await notify_platform()

    count = (
        await db.execute(select(func.count(User.id)).where(User.tenant_id == club_id))
    ).scalar_one()

    pres = (
        await db.execute(
            select(User).where(User.tenant_id == club_id, User.role == UserRole.PRESIDENT)
        )
    ).scalar_one_or_none()

    return ClubResponse(
        id=club.id,
        name=club.name,
        slug=club.slug,
        district=club.district,
        is_active=club.is_active,
        features=club.features or {},
        theme_config=club.theme_config or {},
        created_at=club.created_at,
        member_count=count,
        president=ClubPresidentInfo.model_validate(pres) if pres else None,
        governor=None,
    )


@router.delete("/clubs/{club_id}")
async def delete_club_workspace(
    club_id: uuid.UUID,
    _: User = Depends(verify_super_admin),
    db: AsyncSession = Depends(get_db),
):
    club = (await db.execute(select(Tenant).where(Tenant.id == club_id))).scalar_one_or_none()
    if not club:
        raise HTTPException(status_code=404, detail="Club not found")

    await db.delete(club)
    await db.commit()
    await notify_platform()

    return {"status": "success", "message": f"Club workspace '{club.name}' successfully deleted"}


@router.get("/clubs/{club_id}/billing-history")
async def get_club_billing_history(
    club_id: uuid.UUID,
    _: User = Depends(verify_super_admin),
    db: AsyncSession = Depends(get_db),
):
    """Retrieves official subscription and payment history records for a specific club."""
    club = (await db.execute(select(Tenant).where(Tenant.id == club_id))).scalar_one_or_none()
    if not club:
        raise HTTPException(status_code=404, detail="Club workspace not found")

    feat = club.features or {}
    history = feat.get("payment_history", [])

    return {
        "club_id": club.id,
        "club_name": club.name,
        "current_plan": feat.get("plan_type", "CLUB_EXECUTIVE"),
        "billing_cycle": feat.get("billing_cycle", "YEARLY"),
        "subscription_status": feat.get("subscription_status", "TRIAL"),
        "payment_history": history,
    }


@router.post("/clubs/{club_id}/billing-history")
async def record_club_payment(
    club_id: uuid.UUID,
    payload: RecordClubPaymentRequest,
    _: User = Depends(verify_super_admin),
    db: AsyncSession = Depends(get_db),
):
    """Records a manual SEPA or card payment for a club and activates their license."""
    club = (await db.execute(select(Tenant).where(Tenant.id == club_id))).scalar_one_or_none()
    if not club:
        raise HTTPException(status_code=404, detail="Club workspace not found")

    now = datetime.utcnow().replace(tzinfo=None)
    current_features = dict(club.features or {})
    current_features["subscription_status"] = "ACTIVE"

    cycle_days = 365 if current_features.get("billing_cycle", "YEARLY") == "YEARLY" else 30
    current_features["next_billing_date"] = (now + timedelta(days=cycle_days)).isoformat()

    history = list(current_features.get("payment_history", []))
    new_record = {
        "id": str(uuid.uuid4()),
        "amount_eur": payload.amount_eur,
        "reference_number": payload.reference_number or f"SEPA-{uuid.uuid4().hex[:8].upper()}",
        "notes": payload.notes or "Manual SEPA Bank Transfer Reconciled",
        "paid_at": now.isoformat(),
        "status": "PAID",
    }
    history.insert(0, new_record)
    current_features["payment_history"] = history

    club.features = current_features
    flag_modified(club, "features")
    club.updated_at = now

    await db.commit()
    await db.refresh(club)
    await notify_platform()

    return {"status": "success", "message": "Payment recorded and license activated", "payment_record": new_record}