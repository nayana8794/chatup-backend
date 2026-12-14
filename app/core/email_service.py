# chatup/backend/app/core/email_service.py
import asyncio
import html
import logging
import smtplib
from email.message import EmailMessage
from typing import Optional
import aiohttp

from app.core.config import settings

logger = logging.getLogger("uvicorn.error")


def _send_smtp_sync(to_email: str, subject: str, text_body: str, html_body: str) -> bool:
    if not settings.SMTP_HOST or not settings.SMTP_USER or not settings.SMTP_PASSWORD:
        return False

    from_addr = settings.SMTP_FROM_EMAIL or settings.SMTP_USER
    msg = EmailMessage()
    msg["Subject"] = subject
    msg["From"] = f"ChatUp SaaS <{from_addr}>"
    msg["To"] = to_email
    msg.set_content(text_body)
    msg.add_alternative(html_body, subtype="html")

    with smtplib.SMTP(settings.SMTP_HOST, settings.SMTP_PORT, timeout=15) as server:
        if settings.SMTP_USE_TLS:
            server.starttls()
        server.login(settings.SMTP_USER, settings.SMTP_PASSWORD)
        server.send_message(msg)
    return True


async def send_pilot_inquiry_email(
    recipient_email: str,
    org_name: str,
    country_district: Optional[str],
    contact_name: str,
    contact_email: str,
    contact_phone: Optional[str],
    estimated_members: int,
    selected_plan: Optional[str],
) -> bool:
    """Sends an automated email alert to the configured Admin notification email."""
    clean_recipient = (recipient_email or "").strip()
    if not clean_recipient:
        logger.info("Pilot inquiry saved, but no pilot_notification_email is configured in Settings.")
        return False

    subject = f"New ChatUp Free Pilot Inquiry: {org_name}"
    plan_label = selected_plan or "Club Executive"
    district_label = country_district or "Not specified"
    phone_label = contact_phone or "Not provided"

    text_body = (
        f"New Free Pilot Request Received on chatup.fi\n\n"
        f"Organization: {org_name}\n"
        f"Country / District: {district_label}\n"
        f"Contact Name: {contact_name}\n"
        f"Contact Email: {contact_email}\n"
        f"Contact Phone: {phone_label}\n"
        f"Estimated Members: {estimated_members}\n"
        f"Selected Plan: {plan_label}\n\n"
        f"Open Super Admin Console: https://chatup.fi\n"
    )

    html_body = f"""
    <div style="font-family: Arial, sans-serif; max-width: 600px; margin: 0 auto; border: 1px solid #e2e8f0; border-radius: 12px; overflow: hidden;">
        <div style="background: #002F6C; color: #ffffff; padding: 20px 24px;">
            <h2 style="margin: 0; font-size: 20px;">New Free Pilot Request</h2>
            <p style="margin: 6px 0 0; color: #F2A900; font-weight: bold;">ChatUp Civic-OS • chatup.fi</p>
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
            <a href="https://chatup.fi" style="display: inline-block; background: #002F6C; color: #ffffff; text-decoration: none; padding: 12px 20px; border-radius: 8px; font-weight: bold;">Open Super Admin Console</a>
        </div>
    </div>
    """

    # 1. Try Resend HTTP API if configured
    if settings.RESEND_API_KEY:
        try:
            from_addr = settings.SMTP_FROM_EMAIL or "ChatUp SaaS <noreply@chatup.fi>"
            async with aiohttp.ClientSession() as session:
                async with session.post(
                    "https://api.resend.com/emails",
                    headers={
                        "Authorization": f"Bearer {settings.RESEND_API_KEY}",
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
                    err_txt = await resp.text()
                    logger.warning(f"Resend API email failed ({resp.status}): {err_txt}")
        except Exception as e:
            logger.warning(f"Resend API exception: {e}")

    # 2. Fallback to Standard SMTP if configured
    if settings.SMTP_HOST and settings.SMTP_USER and settings.SMTP_PASSWORD:
        try:
            return await asyncio.to_thread(
                _send_smtp_sync, clean_recipient, subject, text_body, html_body
            )
        except Exception as e:
            logger.warning(f"SMTP email failed: {e}")
            return False

    logger.warning(
        "Email notification skipped: configure RESEND_API_KEY or SMTP_HOST/SMTP_USER/SMTP_PASSWORD in environment variables."
    )
    return False