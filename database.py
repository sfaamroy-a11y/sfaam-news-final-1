"""
database.py - SFAAM NEWS V7 (Async PostgreSQL Enterprise)
- Async SQLAlchemy 2.0 + asyncpg (PostgreSQL primary)
- Auto-fallback to aiosqlite for local dev / when DATABASE_URL=sqlite
- Async connection pool with pre-ping + statement timeout
- Composite indexes for common query patterns (region+date, slug, date desc)
- article_hash + slug for deduplication and SEO-friendly URLs
- ContactMessage + Subscriber tables for admin features
"""
from __future__ import annotations

import os
from datetime import datetime, timedelta
from typing import AsyncGenerator

from dotenv import load_dotenv
from sqlalchemy import Column, Integer, String, Text, DateTime, Index, event, text
from sqlalchemy.orm import DeclarativeBase
from sqlalchemy.ext.asyncio import (
    AsyncSession,
    async_sessionmaker,
    create_async_engine,
)

load_dotenv()

DATABASE_URL = os.getenv("DATABASE_URL", "sqlite+aiosqlite:///./sfaam.db")
DELETE_AFTER = int(os.getenv("DELETE_AFTER_DAYS", "30"))

# Detect dialect so we can apply dialect-specific pragmas / settings
IS_SQLITE = DATABASE_URL.startswith("sqlite")
IS_POSTGRES = DATABASE_URL.startswith("postgres")


# ── Engine ──
# pool_pre_ping  → silently recycle dead connections (Postgres restarts)
# pool_size      → 10 conns (good for Railway's small instances)
# max_overflow   → +20 burst conns under load
# pool_timeout   → 30s wait for a free conn before failing
# pool_recycle   → recycle every 1800s (defeats idle timeouts on managed PG)
engine_kwargs = {
    "echo": False,
    "pool_pre_ping": True,
}

if IS_POSTGRES:
    engine_kwargs.update(
        pool_size=int(os.getenv("PG_POOL_SIZE", "10")),
        max_overflow=int(os.getenv("PG_MAX_OVERFLOW", "20")),
        pool_timeout=30,
        pool_recycle=1800,
    )
    # asyncpg expects postgresql+asyncpg:// scheme
    if DATABASE_URL.startswith("postgresql://"):
        DATABASE_URL = DATABASE_URL.replace(
            "postgresql://", "postgresql+asyncpg://", 1
        )
    elif DATABASE_URL.startswith("postgres://"):
        # Railway often hands out postgres:// → convert
        DATABASE_URL = DATABASE_URL.replace(
            "postgres://", "postgresql+asyncpg://", 1
        )
elif IS_SQLITE:
    if DATABASE_URL.startswith("sqlite:///"):
        DATABASE_URL = DATABASE_URL.replace(
            "sqlite:///", "sqlite+aiosqlite:///", 1
        )
    # SQLite-specific args only valid for the aiosqlite dialect
    engine_kwargs["connect_args"] = {"timeout": 15, "check_same_thread": False}
else:
    raise RuntimeError(
        f"Unsupported DATABASE_URL scheme. Use postgres:// or sqlite:///. Got: {DATABASE_URL}"
    )

engine = create_async_engine(DATABASE_URL, **engine_kwargs)


# Apply SQLite WAL pragmas on every fresh connection — WAL lets readers and
# the background scraper writer coexist without "database is locked" errors.
if IS_SQLITE:
    @event.listens_for(engine.sync_engine, "connect")
    def _set_sqlite_pragma(dbapi_connection, connection_record):
        cur = dbapi_connection.cursor()
        cur.execute("PRAGMA journal_mode=WAL;")
        cur.execute("PRAGMA synchronous=NORMAL;")
        cur.execute("PRAGMA busy_timeout=15000;")
        cur.close()


# Async session factory — fastapi Depends() will pull from this
AsyncSessionLocal = async_sessionmaker(
    bind=engine,
    class_=AsyncSession,
    expire_on_commit=False,
    autoflush=False,
    autocommit=False,
)


class Base(DeclarativeBase):
    pass


# ── Models ──
class Article(Base):
    __tablename__ = "articles"

    id           = Column(Integer, primary_key=True, index=True)
    title        = Column(String(500), nullable=False, index=True)
    slug         = Column(String(600), nullable=True, index=True)
    original_url = Column(String(1000), unique=True, nullable=False)
    ai_content   = Column(Text, nullable=False)
    summary      = Column(Text, nullable=True)
    image_url    = Column(String(1000), nullable=True)
    region       = Column(String(50), nullable=False, index=True)
    meta_desc    = Column(String(300), nullable=True)
    keywords     = Column(String(500), nullable=True)
    views        = Column(Integer, default=0)
    date         = Column(DateTime, default=datetime.utcnow, index=True)
    updated_at   = Column(DateTime, default=datetime.utcnow, onupdate=datetime.utcnow)
    article_hash = Column(String(64), nullable=True, index=True)

    __table_args__ = (
        Index("idx_region_date", "region", "date"),
        Index("idx_slug", "slug"),
        Index("idx_date_desc", date.desc()),
    )

    @property
    def reading_time(self) -> int:
        """Estimated reading time in minutes, ~200 words/min."""
        words = len(self.ai_content.split()) if self.ai_content else 0
        return max(1, round(words / 200))


class ProcessedURL(Base):
    __tablename__ = "processed_urls"
    id       = Column(Integer, primary_key=True)
    url      = Column(String(1000), unique=True, nullable=False)
    saved_at = Column(DateTime, default=datetime.utcnow)


class Subscriber(Base):
    __tablename__ = "subscribers"
    id            = Column(Integer, primary_key=True)
    email         = Column(String(255), unique=True, nullable=False, index=True)
    subscribed_at = Column(DateTime, default=datetime.utcnow)
    active        = Column(Integer, default=1)


class ContactMessage(Base):
    __tablename__ = "contact_messages"
    id      = Column(Integer, primary_key=True)
    name    = Column(String(200), nullable=False)
    email   = Column(String(255), nullable=False, index=True)
    subject = Column(String(300), nullable=True)
    message = Column(Text, nullable=False)
    sent_at = Column(DateTime, default=datetime.utcnow)
    read    = Column(Integer, default=0)


# ── V8: Article Engagement (Likes + Comments) ──
class ArticleLike(Base):
    """Tracks per-article likes. Uses a per-browser fingerprint (sent from
    client localStorage) so we don't need user accounts but can still
    prevent one user from liking the same article thousands of times."""
    __tablename__ = "article_likes"
    id            = Column(Integer, primary_key=True)
    article_id    = Column(Integer, nullable=False, index=True)
    user_fingerprint = Column(String(64), nullable=False)  # IP or random browser id
    created_at    = Column(DateTime, default=datetime.utcnow)
    __table_args__ = (
        Index("idx_article_fp", "article_id", "user_fingerprint", unique=True),
    )


class ArticleComment(Base):
    """Reader comments on articles. No login required — readers can post
    with just a name. Comments are stored server-side and shown to everyone."""
    __tablename__ = "article_comments"
    id         = Column(Integer, primary_key=True)
    article_id = Column(Integer, nullable=False, index=True)
    name       = Column(String(80), nullable=False)
    comment    = Column(Text, nullable=False)
    created_at = Column(DateTime, default=datetime.utcnow, index=True)


# ── Async Dependency for FastAPI ──
async def get_db() -> AsyncGenerator[AsyncSession, None]:
    """Yield an async session. Rolls back on exception, always closes."""
    async with AsyncSessionLocal() as session:
        try:
            yield session
        except Exception:
            await session.rollback()
            raise


async def init_db() -> None:
    """Create tables on app startup. Idempotent."""
    async with engine.begin() as conn:
        await conn.run_sync(Base.metadata.create_all)
    # Optional PG tuning — only no-op if not Postgres
    if IS_POSTGRES:
        async with engine.begin() as conn:
            await conn.execute(text("SET statement_timeout = 30000;"))  # 30s
    print("[SFAAM NEWS V7] Async database ready.")


async def delete_old_articles() -> None:
    """Background cleanup of articles older than DELETE_AFTER days."""
    async with AsyncSessionLocal() as db:
        try:
            cutoff = datetime.utcnow() - timedelta(days=DELETE_AFTER)
            # Pull old URLs first so we can clean ProcessedURL rows too
            result = await db.execute(
                text("SELECT original_url FROM articles WHERE date < :c"),
                {"c": cutoff},
            )
            old_urls = [r[0] for r in result.fetchall()]
            if old_urls:
                await db.execute(
                    text("DELETE FROM processed_urls WHERE url = ANY(:u)"),
                    {"u": old_urls},
                ) if IS_POSTGRES else None
            # Delete old articles
            await db.execute(text("DELETE FROM articles WHERE date < :c"), {"c": cutoff})
            await db.commit()
            if old_urls:
                print(f"[SFAAM NEWS V7] {len(old_urls)} old articles deleted.")
        except Exception as e:
            await db.rollback()
            print(f"Cleanup error: {e}")
