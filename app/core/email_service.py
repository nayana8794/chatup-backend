# chatup/backend/app/core/email_service.py
import asyncio
import html
import logging
import smtplib
from email.message import EmailMessage
from typing import Optional
import aiohttp
from sqlalchemy.ext.asyncio import AsyncSession
from sqlalchemy import select

from app.core.config import settings
from app.models.platform import PlatformSetting

logger = logging.getLogger("uvicorn.error")


async def get_db_email_config(db: AsyncSession) -> dict:
    try:
        row = (
            await db.execute(
                select(PlatformSetting).where(PlatformSetting.key == "pricing_config")
            )
        ).scalar_one_or_none()
        if row and isinstance(row.value_json, dict):
            j = row.value_json
            return {
                "resend_api_key": j.get("resend_api_key") or settings.RESEND_API_KEY,
                "smtp_host": j.get("smtp_host") or settings.SMTP_HOST,
                "smtp_port": int(j.get("smtp_port") or settings.SMTP_PORT or 587),
                "smtp_user": j.get("smtp_user") or settings.SMTP_USER,
                "smtp_password": j.get("smtp_password") or settings.SMTP_PASSWORD,
                "smtp_from_email": j.get("smtp_from_email") or settings.SMTP_FROM_EMAIL,
                "smtp_use_tls": bool(j.get("smtp_use_tls", settings.SMTP_USE_TLS)),
            }
    except Exception:
        pass
    return {
        "resend_api_key": settings.RESEND_API_KEY,
        "smtp_host": settings.SMTP_HOST,
        "smtp_port": settings.SMTP_PORT,
        "smtp_user": settings.SMTP_USER,
        "smtp_password": settings.SMTP_PASSWORD,
        "smtp_from_email": settings.SMTP_FROM_EMAIL,
        "smtp_use_tls": settings.SMTP_USE_TLS,
    }


def _send_smtp_sync(cfg: dict, to_email: str, subject: str, text_body: str, html_body: str) -> bool:
    if not cfg["smtp_host"] or not cfg["smtp_user"] or not cfg["smtp_password"]:
        return False

    from_addr = cfg["smtp_from_email"] or cfg["smtp_user"]
    msg = EmailMessage()
    msg["Subject"] = subject
    msg["From"] = f"HeimoDESK SaaS <{from_addr}>"
    msg["To"] = to_email
    msg.set_content(text_body)
    msg.add_alternative(html_body, subtype="html")

    with smtplib.SMTP(cfg["smtp_host"], cfg["smtp_port"], timeout=15) as server:
        if cfg["smtp_use_tls"]:
            server.starttls()
        server.login(cfg["smtp_user"], cfg["smtp_password"])
        server.send_message(msg)
    return True


async def send_pilot_inquiry_email(
    db: AsyncSession,
    recipient_email: str,
    org_name: str,
    country_district: Optional[str],
    contact_name: str,
    contact_email: str,
    contact_phone: Optional[str],
    estimated_members: int,
    selected_plan: Optional[str],
) -> bool:
    clean_recipient = (recipient_email or "").strip()
    if not clean_recipient:
        return False

    cfg = await get_db_email_config(db)
    portal_url = (settings.FRONTEND_URL or "https://www.heimodesk.fi").rstrip("/")

    subject = f"New HeimoDESK Free Pilot Inquiry: {org_name}"
    plan_label = selected_plan or "Club Executive"
    district_label = country_district or "Not specified"
    phone_label = contact_phone or "Not provided"

    text_body = (
        f"New Free Pilot Request Received on heimodesk.fi\n\n"
        f"Organization: {org_name}\n"
        f"Country / District: {district_label}\n"
        f"Contact Name: {contact_name}\n"
        f"Contact Email: {contact_email}\n"
        f"Contact Phone: {phone_label}\n"
        f"Estimated Members: {estimated_members}\n"
        f"Selected Plan: {plan_label}\n\n"
        f"Open Super Admin Console: {portal_url}\n"
    )

    html_body = f"""
    <div style="font-family: Arial, sans-serif; max-width: 600px; margin: 0 auto; border: 1px solid #e2e8f0; border-radius: 12px; overflow: hidden;">
        <div style="background: #002F6C; color: #ffffff; padding: 20px 24px;">
            <h2 style="margin: 0; font-size: 20px;">New Free Pilot Request</h2>
            <p style="margin: 6px 0 0; color: #F2A900; font-weight: bold;">HeimoDESK Civic-OS • heimodesk.fi</p>
        </div>
        <div style="padding: 24px; color: #1e293b;">
            <p style="margin-top: 0;">A new association has requested a free pilot workspace:</p>
            <table style="width: 100%; border-collapse: collapse; margin: 16px 0;">
                <tr><td style="padding: 8px; border-bottom: 1px solid #e2e8f0; font-weight: bold;">Organization</td><td style="padding: 8px; border-bottom: 1px solid #e2e8f0;">{html.escape(org_name)}</td></tr>
                <tr><td style="padding: 8px; border-bottom: 1px solid #e2e8f0; font-weight: bold;">Country / District</td><td style="padding: 8px; border-bottom: 1px solid #e2e8f0;">{html.escape(district_label)}</td></tr>
                <tr><td style="padding: 8px; border-bottom: 1px solid #e2e8f0; font-weight: bold;">Contact Person</td><td style="padding: 8px; border-bottom: 1px solid #e2e8f0;">{html.escape(contact_name)}</td></tr>
                <tr><td style="padding: 8px; border-bottom: 1px solid #e2e8f0; font-weight: bold;">Email</td><td style="padding: 8px; border-bottom: 1px solid #e2e8f0;">{html.escape(contact_email)}</td></tr>
                <tr><td style="padding: 8px; border-bottom: 1px solid #e2e8f0; font-weight: bold;">Phone</td><td style="padding: 8px; border-bottom: 1px solid #e2e8f0;">{html.escape(phone_label)}</td></tr>
                <tr><td style="padding: 8px; border-bottom: 1px solid #e2e8f0; font-weight: bold;">Estimated Members</td><td style="padding: 8px; border-bottom: 1px solid #e2e8f0;">{estimated_members}</td></tr>
                <tr><td style="padding: 8px; border-bottom: 1px solid #e2e8f0; font-weight: bold;">Selected Plan</td><td style="padding: 8px; border-bottom: 1px solid #e2e8f0;">{html.escape(plan_label)}</td></tr>
            </table>
            <a href="{html.escape(portal_url)}" style="display: inline-block; background: #002F6C; color: #ffffff; text-decoration: none; padding: 12px 20px; border-radius: 8px; font-weight: bold;">Open Super Admin Console</a>
        </div>
    </div>
    """

    if cfg["resend_api_key"]:
        try:
            from_addr = cfg["smtp_from_email"] or "HeimoDESK SaaS <noreply@heimodesk.fi>"
            async with aiohttp.ClientSession() as session:
                async with session.post(
                    "https://api.resend.com/emails",
                    headers={
                        "Authorization": f"Bearer {cfg['resend_api_key']}",
                        "Content-Type": "application/json",
                    },
                    json={
                        "from": from_addr,
                        "to": [clean_recipient],
                        "subject": subject,
                        "text": text_body,
                        "html": html_body,
                    },
                    timeout=aiohttp.ClientTimeout(total=15),
                ) as resp:
                    if 200 <= resp.status < 300:
                        return True
        except Exception:
            pass

    if cfg["smtp_host"] and cfg["smtp_user"] and cfg["smtp_password"]:
        try:
            return await asyncio.to_thread(
                _send_smtp_sync, cfg, clean_recipient, subject, text_body, html_body
            )
        except Exception:
            pass

    return False