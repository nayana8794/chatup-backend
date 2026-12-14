from pydantic_settings import BaseSettings

class Settings(BaseSettings):
    PROJECT_NAME: str = "ChatUp SaaS"
    DEBUG: bool = True
    DATABASE_URL: str

    # Web Push Notification Settings (VAPID)
    VAPID_PUBLIC_KEY: str = ""
    VAPID_PRIVATE_KEY: str = ""
    VAPID_CLAIM_EMAIL: str = "mailto:admin@chatup.com"

    # Optional Email Notification Settings (SMTP or Resend API)
    SMTP_HOST: str = ""
    SMTP_PORT: int = 587
    SMTP_USER: str = ""
    SMTP_PASSWORD: str = ""
    SMTP_FROM_EMAIL: str = ""
    SMTP_USE_TLS: bool = True
    RESEND_API_KEY: str = ""


    class Config:
        env_file = ".env"
        extra = "allow"

settings = Settings()