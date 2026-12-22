# chatup/backend/app/core/config.py
from pydantic_settings import BaseSettings


class Settings(BaseSettings):
    PROJECT_NAME: str = "HeimoDESK SaaS"
    DEBUG: bool = True
    DATABASE_URL: str
    FRONTEND_URL: str = "https://www.heimodesk.fi"

    # Web Push Notification Settings (VAPID)
    VAPID_PUBLIC_KEY: str = ""
    VAPID_PRIVATE_KEY: str = ""
    VAPID_CLAIM_EMAIL: str = "mailto:admin@heimodesk.fi"

    # Optional Email Notification Settings (SMTP or Resend API)
    SMTP_HOST: str = ""
    SMTP_PORT: int = 587
    SMTP_USER: str = ""
    SMTP_PASSWORD: str = ""
    SMTP_FROM_EMAIL: str = ""
    SMTP_USE_TLS: bool = True
    RESEND_API_KEY: str = ""

    # Dedicated WebRTC TURN Relay Settings (Essential for VPN / Restrictive Firewalls)
    CLOUDFLARE_TURN_TOKEN_ID: str = ""
    CLOUDFLARE_TURN_API_TOKEN: str = ""
    METERED_TURN_DOMAIN: str = ""
    METERED_TURN_API_KEY: str = ""
    TURN_URLS: str = ""
    TURN_USERNAME: str = ""
    TURN_CREDENTIAL: str = ""

    class Config:
        env_file = ".env"
        extra = "allow"


settings = Settings()