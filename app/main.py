# chatup/backend/app/main.py
import os
from fastapi import FastAPI, Depends
from fastapi.middleware.cors import CORSMiddleware
from fastapi.staticfiles import StaticFiles
from sqlalchemy.ext.asyncio import AsyncSession
from sqlalchemy import text

from app.core.database import get_db, engine, Base, AsyncSessionLocal
from app.core.config import settings

# Ensure models are imported so Base.metadata knows about them
import app.models.event_proposal
import app.models.calendar_entry
import app.models.chat
import app.models.platform

# Router Imports
from app.api.v1.auth import router as auth_router
from app.api.v1.members import router as members_router
from app.api.v1.admin import router as admin_router, load_platform_settings_from_db
from app.api.v1.meeting_minutes import router as mom_router
from app.api.v1.chat import router as chat_router
from app.api.v1.events import router as events_router
from app.api.v1.calendar import router as calendar_router
from app.api.v1.financial import router as financial_router
from app.api.v1.calling import router as calling_router
from app.api.v1.social import router as social_router
from app.api.v1.push import router as push_router
from app.api.v1.polls import router as polls_router
from app.api.v1.documents import router as documents_router
from app.api.v1.bookkeeping import router as bookkeeping_router
from app.api.v1.financial_sheets import router as financial_sheets_router
from app.api.v1.governor import router as governor_router
from app.api.v1.proposals import router as proposals_router

app = FastAPI(
    title="HeimoDESK API",
    version="1.0.0",
    description="SaaS Backend for Community Clubs",
)


@app.on_event("startup")
async def init_tables():
    async with engine.begin() as conn:
        await conn.run_sync(Base.metadata.create_all)
        try:
            await conn.execute(text("ALTER TABLE chat_messages ADD COLUMN IF NOT EXISTS is_edited BOOLEAN DEFAULT FALSE;"))
            await conn.execute(text("ALTER TABLE chat_messages ADD COLUMN IF NOT EXISTS edited_at TIMESTAMP WITHOUT TIME ZONE;"))
            await conn.execute(text("ALTER TABLE chat_messages ADD COLUMN IF NOT EXISTS is_deleted BOOLEAN DEFAULT FALSE;"))
            await conn.execute(text("ALTER TABLE chat_messages ADD COLUMN IF NOT EXISTS reactions JSONB DEFAULT '{}'::jsonb;"))
            await conn.execute(text("ALTER TABLE chat_messages ADD COLUMN IF NOT EXISTS reply_to_id UUID;"))
            await conn.execute(text("ALTER TABLE chat_messages ADD COLUMN IF NOT EXISTS reply_snippet TEXT;"))
            await conn.execute(text("ALTER TABLE chat_messages ADD COLUMN IF NOT EXISTS attachment_url VARCHAR(1024);"))
            await conn.execute(text("ALTER TABLE chat_messages ADD COLUMN IF NOT EXISTS attachment_name VARCHAR(255);"))
            await conn.execute(text("ALTER TABLE chat_messages ADD COLUMN IF NOT EXISTS attachment_type VARCHAR(100);"))
            await conn.execute(text("ALTER TABLE chat_messages ADD COLUMN IF NOT EXISTS attachment_size INTEGER;"))
            await conn.execute(text("ALTER TABLE chat_messages ADD COLUMN IF NOT EXISTS is_pinned BOOLEAN DEFAULT FALSE;"))
            await conn.execute(text("ALTER TABLE chat_messages ADD COLUMN IF NOT EXISTS pinned_at TIMESTAMP WITHOUT TIME ZONE;"))
            await conn.execute(text("ALTER TABLE chat_messages ADD COLUMN IF NOT EXISTS pinned_by_id UUID;"))
        except Exception:
            pass

    # Hydrate persistent platform pricing & notification email from Neon PostgreSQL on startup
    try:
        async with AsyncSessionLocal() as db:
            await load_platform_settings_from_db(db)
    except Exception:
        pass


# Explicit CORS configuration for heimodesk.fi, heimodesk.com, legacy chatup.fi, and Vercel previews
origins = [
    "https://heimodesk.fi",
    "https://www.heimodesk.fi",
    "https://heimodesk.com",
    "https://www.heimodesk.com",
    "https://chatup.fi",
    "https://www.chatup.fi",
    "http://localhost:5173",
    "http://127.0.0.1:5173",
    "http://localhost:3000",
]

app.add_middleware(
    CORSMiddleware,
    allow_origins=origins,
    allow_origin_regex=r"https://.*\.vercel\.app",
    allow_credentials=True,
    allow_methods=["*"],
    allow_headers=["*"],
)

# Static files mounting
BASE_DIR = os.path.dirname(os.path.abspath(__file__))
STATIC_DIR = os.path.join(BASE_DIR, "static")
os.makedirs(os.path.join(STATIC_DIR, "uploads"), exist_ok=True)
app.mount("/static", StaticFiles(directory=STATIC_DIR), name="static")

# Include All Routers with /api/v1 Prefix
app.include_router(auth_router, prefix="/api/v1")
app.include_router(members_router, prefix="/api/v1")
app.include_router(admin_router, prefix="/api/v1")
app.include_router(mom_router, prefix="/api/v1")
app.include_router(chat_router, prefix="/api/v1")
app.include_router(events_router, prefix="/api/v1")
app.include_router(calendar_router, prefix="/api/v1")
app.include_router(financial_router, prefix="/api/v1")
app.include_router(calling_router, prefix="/api/v1")
app.include_router(social_router, prefix="/api/v1")
app.include_router(push_router, prefix="/api/v1")
app.include_router(polls_router, prefix="/api/v1")
app.include_router(documents_router, prefix="/api/v1")
app.include_router(bookkeeping_router, prefix="/api/v1")
app.include_router(financial_sheets_router, prefix="/api/v1")
app.include_router(governor_router, prefix="/api/v1")
app.include_router(proposals_router, prefix="/api/v1")


@app.get("/")
def read_root():
    return {"message": "Welcome to HeimoDESK API Platform (Live on Cloud)"}


@app.get("/health/db")
async def check_db_health(db: AsyncSession = Depends(get_db)):
    try:
        await db.execute(text("SELECT 1"))
        return {"status": "healthy", "database": "connected successfully"}
    except Exception as e:
        return {"status": "unhealthy", "error": str(e)}