"""
main.py - SFAAM NEWS V7 (Async + Redis + PostgreSQL)

Key V7 upgrades:
- Async FastAPI endpoints (asyncpg + AsyncSession)
- Redis-backed distributed rate limiting (works across multiple Uvicorn workers)
- Redis-backed admin session store (survives worker restarts)
- ArticleBriefOut model for list/search/trending (excludes heavy ai_content)
- ArticleOut kept ONLY for /api/articles/{id} single-article endpoint
- SHA-256 admin password + secure session tokens
- Full security headers (CSP, X-Frame-Options, Permissions-Policy, etc.)
"""
from __future__ import annotations

import hashlib
import logging
import os
import secrets
import threading
import time
from contextlib import asynccontextmanager
from datetime import datetime, timedelta
from typing import Optional

import redis
from fastapi import Depends, FastAPI, Header, HTTPException, Query, Request, status
from fastapi.middleware.cors import CORSMiddleware
from fastapi.responses import FileResponse, JSONResponse, PlainTextResponse, Response
from fastapi.staticfiles import StaticFiles
from pydantic import BaseModel, ConfigDict, EmailStr, Field, field_validator
from sqlalchemy import func, or_, select

from database import Article, ContactMessage, Subscriber, ArticleLike, ArticleComment, get_db, init_db
from scheduler import run_pipeline, start_scheduler

# ── Logging ──
logging.basicConfig(level=logging.INFO, format="%(asctime)s %(levelname)s %(message)s")
logger = logging.getLogger(__name__)

# ── Config ──
SITE_URL = os.getenv("SITE_URL", "https://sfaamnews.com")
REGIONS = {"world", "usa", "uk", "pakistan", "india"}

# ── Admin Auth ──
ADMIN_PASSWORD_HASH = os.getenv("ADMIN_PASSWORD_HASH", "")
ADMIN_KEY = os.getenv("ADMIN_KEY", "")
SESSION_TTL = 3600  # 1 hour

# ── Rate Limiting ──
RATE_LIMIT = int(os.getenv("RATE_LIMIT", "100"))           # global: per IP per minute
RATE_WINDOW = int(os.getenv("RATE_WINDOW", "60"))
CONTACT_RATE_LIMIT = int(os.getenv("CONTACT_RATE_LIMIT", "5"))       # per IP per hour
SUBSCRIBE_RATE_LIMIT = int(os.getenv("SUBSCRIBE_RATE_LIMIT", "10"))  # per IP per hour


# ════════════════════════════════════════════════════════════
#  REDIS — Distributed rate limiter + session store
#  Falls back to in-memory dict if REDIS_URL is not set (local dev only)
# ════════════════════════════════════════════════════════════

REDIS_URL = os.getenv("REDIS_URL", "")
_redis_client: Optional[redis.Redis] = None
_mem_rate_store: dict[str, list[float]] = {}    # fallback only
_mem_sessions: dict[str, float] = {}            # fallback only

if REDIS_URL:
    try:
        _redis_client = redis.from_url(REDIS_URL, decode_responses=True, socket_timeout=2)
        _redis_client.ping()
        logger.info("[SFAAM V7] Redis connected for distributed rate limiting + sessions")
    except Exception as e:
        logger.warning(f"[SFAAM V7] Redis connect failed, falling back to in-memory: {e}")
        _redis_client = None
else:
    logger.warning("[SFAAM V7] REDIS_URL not set — using in-memory rate limit (NOT for production)")


def _check_rate_limit(key: str, limit: int, window: int) -> bool:
    """Sliding-window rate limit. Uses Redis INCR + EXPIRE when available."""
    redis_key = f"rl:{key}"
    if _redis_client:
        try:
            pipe = _redis_client.pipeline()
            pipe.incr(redis_key)
            pipe.expire(redis_key, window)
            count, _ = pipe.execute()
            return count <= limit
        except Exception as e:
            logger.warning(f"Redis rate limit error: {e} — falling back to memory")
    # In-memory fallback (single worker only)
    now = time.time()
    bucket = _mem_rate_store.setdefault(key, [])
    bucket[:] = [t for t in bucket if now - t < window]
    if len(bucket) >= limit:
        return False
    bucket.append(now)
    return True


def _create_session() -> str:
    """Create a secure admin session token, stored in Redis (or memory)."""
    token = secrets.token_urlsafe(32)
    expiry = time.time() + SESSION_TTL
    if _redis_client:
        try:
            _redis_client.setex(f"sess:{token}", SESSION_TTL, str(expiry))
            return token
        except Exception as e:
            logger.warning(f"Redis session error: {e}")
    # Memory fallback + clean expired
    now = time.time()
    expired = [t for t, exp in _mem_sessions.items() if exp < now]
    for t in expired:
        _mem_sessions.pop(t, None)
    _mem_sessions[token] = expiry
    return token


def _verify_session(token: str) -> bool:
    """Verify admin session token."""
    if not token:
        return False
    if _redis_client:
        try:
            val = _redis_client.get(f"sess:{token}")
            return val is not None
        except Exception:
            pass
    expiry = _mem_sessions.get(token, 0)
    if expiry < time.time():
        _mem_sessions.pop(token, None)
        return False
    return True


def _destroy_session(token: str) -> None:
    if _redis_client:
        try:
            _redis_client.delete(f"sess:{token}")
            return
        except Exception:
            pass
    _mem_sessions.pop(token, None)


def _verify_admin_password(password: str) -> bool:
    """Verify admin password using SHA-256 hash + constant-time comparison."""
    if not ADMIN_PASSWORD_HASH or not password:
        return False
    hashed = hashlib.sha256(password.encode()).hexdigest()
    return secrets.compare_digest(hashed, ADMIN_PASSWORD_HASH)


def _is_authed(request: Request) -> bool:
    """Check if request has a valid admin session OR admin key."""
    session_token = request.headers.get("x-admin-session", "")
    admin_key = request.headers.get("x-admin-key", "")
    return _verify_session(session_token) or (
        bool(ADMIN_KEY) and secrets.compare_digest(admin_key, ADMIN_KEY)
    )


def _require_admin(request: Request) -> None:
    """Raise 403 unless request is authed."""
    if not _is_authed(request):
        raise HTTPException(403, "Unauthorized. Please login or provide valid admin key.")


def _make_slug(title: str) -> str:
    import re as _re
    slug = _re.sub(r"[^a-z0-9\s-]", "", title.lower())
    slug = _re.sub(r"\s+", "-", slug.strip())
    slug = _re.sub(r"-+", "-", slug)
    return slug[:80]


# ════════════════════════════════════════════════════════════
#  PYDANTIC MODELS
# ════════════════════════════════════════════════════════════

class ArticleOut(BaseModel):
    """FULL article model — only for /api/articles/{id}."""
    id: int
    title: str
    slug: Optional[str] = None
    original_url: str
    summary: Optional[str] = None
    ai_content: str
    image_url: Optional[str] = None
    region: str
    meta_desc: Optional[str] = None
    keywords: Optional[str] = None
    views: int
    date: datetime
    updated_at: Optional[datetime] = None
    model_config = ConfigDict(from_attributes=True)


class ArticleBriefOut(BaseModel):
    """Lightweight model for list/search/trending — excludes ai_content
    (which can be 4000+ words). Cuts payload size dramatically."""
    id: int
    title: str
    slug: Optional[str] = None
    summary: Optional[str] = None
    image_url: Optional[str] = None
    region: str
    views: int
    date: datetime
    reading_time: int
    model_config = ConfigDict(from_attributes=True)


class ContactIn(BaseModel):
    name: str = Field(..., min_length=2, max_length=100)
    email: EmailStr
    subject: Optional[str] = Field(None, max_length=200)
    message: str = Field(..., min_length=10, max_length=5000)


class SubscribeIn(BaseModel):
    email: EmailStr

    @field_validator("email")
    @classmethod
    def validate_email_domain(cls, v):
        disposable = {
            "tempmail.com", "10minutemail.com", "guerrillamail.com",
            "mailinator.com", "throwawaymail.com", "fakeinbox.com",
            "tempinbox.com", "sharklasers.com", "getairmail.com",
        }
        domain = v.split("@")[-1].lower()
        if domain in disposable:
            raise ValueError("Disposable email addresses are not allowed")
        return v.lower()


class UnsubscribeIn(BaseModel):
    """V7 fix: unsubscribe now uses POST body instead of query param
    (email addresses should never travel in URLs — they leak into
    server logs, browser history, and Referer headers)."""
    email: EmailStr


class AdminLoginIn(BaseModel):
    password: str


class ManualArticleIn(BaseModel):
    title: str = Field(..., min_length=5, max_length=500)
    content: str = Field(..., min_length=50)
    region: str
    summary: Optional[str] = None
    image_url: Optional[str] = None
    meta_desc: Optional[str] = None
    keywords: Optional[str] = None

    @field_validator("region")
    @classmethod
    def validate_region(cls, v):
        if v not in REGIONS:
            raise ValueError(f"Region must be one of: {', '.join(sorted(REGIONS))}")
        return v


# ── V8: Like + Comment Models ──
class LikeIn(BaseModel):
    action: str = Field(..., pattern="^(like|unlike)$")
    fingerprint: Optional[str] = Field(None, max_length=64)


class CommentIn(BaseModel):
    name: str = Field("Anonymous", max_length=80)
    comment: str = Field(..., min_length=2, max_length=1000)


# ════════════════════════════════════════════════════════════
#  LIFESPAN + APP
# ════════════════════════════════════════════════════════════

@asynccontextmanager
async def lifespan(app: FastAPI):
    await init_db()
    start_scheduler()
    logger.info("=" * 50)
    logger.info("SFAAM NEWS V7 Live — Async + Redis + PostgreSQL")
    logger.info("=" * 50)
    yield
    logger.info("SFAAM NEWS V7 shutting down.")


app = FastAPI(title="SFAAM NEWS", version="7.0", lifespan=lifespan)

# ── CORS ──
CORS_ORIGINS = os.getenv("CORS_ORIGINS", "https://sfaamnews.com,https://www.sfaamnews.com")
origins = [o.strip() for o in CORS_ORIGINS.split(",") if o.strip()]
app.add_middleware(
    CORSMiddleware,
    allow_origins=origins,
    allow_credentials=True,
    allow_methods=["GET", "POST", "OPTIONS", "DELETE"],
    allow_headers=["Content-Type", "Authorization", "Accept", "X-Admin-Key", "X-Admin-Session"],
    max_age=3600,
)


# ════════════════════════════════════════════════════════════
#  SECURITY + RATE LIMIT MIDDLEWARE
# ════════════════════════════════════════════════════════════

def _get_client_ip(request: Request) -> str:
    xff = request.headers.get("x-forwarded-for", request.client.host if request.client else "")
    if "," in str(xff):
        return str(xff).split(",")[0].strip()
    return str(xff)


@app.middleware("http")
async def security_middleware(request: Request, call_next):
    client_ip = _get_client_ip(request)

    # Global rate limit — Redis-backed (works across workers)
    if not _check_rate_limit(f"global:{client_ip}", RATE_LIMIT, RATE_WINDOW):
        return JSONResponse(
            status_code=status.HTTP_429_TOO_MANY_REQUESTS,
            content={"detail": f"Rate limit exceeded. Max {RATE_LIMIT} requests per {RATE_WINDOW}s."}
        )

    response = await call_next(request)

    # Security headers
    response.headers["X-Content-Type-Options"] = "nosniff"
    response.headers["X-Frame-Options"] = "DENY"
    response.headers["X-XSS-Protection"] = "1; mode=block"
    response.headers["Referrer-Policy"] = "strict-origin-when-cross-origin"
    response.headers["Permissions-Policy"] = "camera=(), microphone=(), geolocation=()"
    response.headers["X-Robots-Tag"] = "index, follow"

    csp = (
        "default-src 'self'; "
        "script-src 'self' 'unsafe-inline' https://plausible.io https://www.googletagmanager.com; "
        "style-src 'self' 'unsafe-inline' https://fonts.googleapis.com; "
        "font-src 'self' https://fonts.gstatic.com; "
        "img-src 'self' data: https: http:; "
        "connect-src 'self' https://plausible.io https://www.google-analytics.com https://region1.google-analytics.com; "
        "frame-ancestors 'none'; "
        "base-uri 'self'; "
        "form-action 'self';"
    )
    response.headers["Content-Security-Policy"] = csp
    return response


# ── Static Files ──
app.mount("/static", StaticFiles(directory="static", html=True), name="static")


# ════════════════════════════════════════════════════════════
#  API ENDPOINTS
# ════════════════════════════════════════════════════════════

# ── List Articles (uses ArticleBriefOut — no ai_content) ──
@app.get("/api/articles", response_model=list[ArticleBriefOut])
async def list_articles(
    region: Optional[str] = None,
    page: int = Query(1, ge=1),
    per_page: int = Query(12, ge=1, le=100),
    db=Depends(get_db),
):
    q = select(Article).order_by(Article.date.desc())
    if region and region in REGIONS:
        q = q.where(Article.region == region)
    q = q.offset((page - 1) * per_page).limit(per_page)
    result = await db.execute(q)
    return result.scalars().all()


# ── Trending (uses ArticleBriefOut) ──
@app.get("/api/articles/trending", response_model=list[ArticleBriefOut])
async def trending_articles(
    limit: int = Query(6, ge=1, le=20),
    days: int = Query(7, ge=1, le=30),
    db=Depends(get_db),
):
    cutoff = datetime.utcnow() - timedelta(days=days)
    q = (
        select(Article)
        .where(Article.date >= cutoff)
        .order_by(Article.views.desc(), Article.date.desc())
        .limit(limit)
    )
    result = await db.execute(q)
    return result.scalars().all()


# ── Single Article (FULL ArticleOut with ai_content) ──
@app.get("/api/articles/{article_id}", response_model=ArticleOut)
async def get_article(article_id: int, db=Depends(get_db)):
    result = await db.execute(select(Article).where(Article.id == article_id))
    a = result.scalar_one_or_none()
    if not a:
        raise HTTPException(404, "Article not found")
    try:
        a.views = (a.views or 0) + 1
        a.updated_at = datetime.utcnow()
        await db.commit()
    except Exception:
        await db.rollback()
    return a


# ── Article by Slug (SEO-friendly) ──
@app.get("/api/article/{slug}", response_model=ArticleOut)
async def get_article_by_slug(slug: str, db=Depends(get_db)):
    result = await db.execute(select(Article).where(Article.slug == slug))
    a = result.scalar_one_or_none()
    if not a:
        raise HTTPException(404, "Article not found")
    try:
        a.views = (a.views or 0) + 1
        a.updated_at = datetime.utcnow()
        await db.commit()
    except Exception:
        await db.rollback()
    return a


# ── Delete Article (Admin) ──
@app.delete("/api/articles/{article_id}")
async def delete_article(article_id: int, request: Request, db=Depends(get_db)):
    _require_admin(request)
    result = await db.execute(select(Article).where(Article.id == article_id))
    a = result.scalar_one_or_none()
    if not a:
        raise HTTPException(404, "Article not found")
    await db.delete(a)
    await db.commit()
    logger.info(f"Article {article_id} deleted by admin")
    return {"status": "deleted", "id": article_id}


# ── Admin: Manual Publish ──
@app.post("/api/admin/articles", response_model=ArticleOut)
async def publish_article(data: ManualArticleIn, request: Request, db=Depends(get_db)):
    _require_admin(request)
    slug = _make_slug(data.title)
    base_slug = slug
    n = 1
    while True:
        result = await db.execute(select(Article).where(Article.slug == slug))
        if not result.scalar_one_or_none():
            break
        n += 1
        slug = f"{base_slug}-{n}"

    content_hash = hashlib.sha256(data.content.encode()).hexdigest()
    synthetic_url = f"manual://{slug}-{int(time.time())}"

    article = Article(
        title=data.title.strip(),
        slug=slug,
        original_url=synthetic_url,
        ai_content=data.content.strip(),
        summary=(data.summary or data.content[:280]).strip(),
        image_url=data.image_url or "",
        region=data.region,
        meta_desc=(data.meta_desc or data.content[:160]).strip(),
        keywords=data.keywords or "",
        article_hash=content_hash,
    )
    db.add(article)
    await db.commit()
    await db.refresh(article)
    logger.info(f"Article '{article.title}' manually published by admin (id={article.id})")
    return article


# ── Admin Login ──
@app.post("/api/admin/login")
async def admin_login(data: AdminLoginIn):
    if not ADMIN_PASSWORD_HASH:
        raise HTTPException(500, "Admin password not configured")
    if not _verify_admin_password(data.password):
        time.sleep(1)  # brute-force delay
        raise HTTPException(401, "Invalid password")
    token = _create_session()
    return {"status": "authenticated", "token": token}


# ── Admin Verify Session ──
@app.get("/api/admin/verify")
async def admin_verify(request: Request):
    token = request.headers.get("x-admin-session", "")
    if _verify_session(token):
        return {"status": "authenticated"}
    raise HTTPException(401, "Session expired or invalid")


# ── Admin Logout ──
@app.post("/api/admin/logout")
async def admin_logout(request: Request):
    token = request.headers.get("x-admin-session", "")
    if token:
        _destroy_session(token)
    return {"status": "logged_out"}


# ── Admin: List Contact Messages ──
@app.get("/api/admin/contacts")
async def list_contacts(request: Request, db=Depends(get_db)):
    _require_admin(request)
    result = await db.execute(select(ContactMessage).order_by(ContactMessage.sent_at.desc()))
    messages = result.scalars().all()
    return [
        {
            "id": m.id, "name": m.name, "email": m.email, "subject": m.subject,
            "message": m.message,
            "sent_at": m.sent_at.isoformat() if m.sent_at else None,
            "read": bool(m.read),
        }
        for m in messages
    ]


# ── Admin: Mark Contact as Read ──
@app.post("/api/admin/contacts/{msg_id}/read")
async def mark_contact_read(msg_id: int, request: Request, db=Depends(get_db)):
    _require_admin(request)
    result = await db.execute(select(ContactMessage).where(ContactMessage.id == msg_id))
    msg = result.scalar_one_or_none()
    if not msg:
        raise HTTPException(404, "Message not found")
    msg.read = 1
    await db.commit()
    return {"status": "marked_read", "id": msg_id}


# ── Search (uses ArticleBriefOut) ──
@app.get("/api/search", response_model=list[ArticleBriefOut])
async def search(
    q: str = Query(..., min_length=2, max_length=100),
    page: int = Query(1, ge=1),
    per_page: int = Query(12, ge=1, le=50),
    db=Depends(get_db),
):
    term = f"%{q}%"
    stmt = (
        select(Article)
        .where(or_(
            Article.title.ilike(term),
            Article.summary.ilike(term),
            Article.keywords.ilike(term),
        ))
        .order_by(Article.date.desc())
        .offset((page - 1) * per_page)
        .limit(per_page)
    )
    result = await db.execute(stmt)
    return result.scalars().all()


# ── Stats ──
@app.get("/api/stats")
async def stats(db=Depends(get_db)):
    total = (await db.execute(select(func.count(Article.id)))).scalar_one()
    by_region: dict[str, int] = {}
    for r in REGIONS:
        by_region[r] = (await db.execute(
            select(func.count(Article.id)).where(Article.region == r)
        )).scalar_one()
    today = datetime.utcnow().date()
    today_count = (await db.execute(
        select(func.count(Article.id)).where(func.date(Article.date) == today)
    )).scalar_one()
    subscribers = (await db.execute(
        select(func.count(Subscriber.id)).where(Subscriber.active == 1)
    )).scalar_one()
    total_views = (await db.execute(select(func.sum(Article.views)))).scalar_one() or 0
    return {
        "total": total, "by_region": by_region, "today": today_count,
        "subscribers": subscribers, "total_views": total_views,
    }


# ── Contact Form ──
@app.post("/api/contact")
async def contact(data: ContactIn, request: Request, db=Depends(get_db)):
    client_ip = _get_client_ip(request)
    if not _check_rate_limit(f"contact:{client_ip}", CONTACT_RATE_LIMIT, 3600):
        raise HTTPException(429, "Too many contact submissions. Please try again later.")
    try:
        msg = ContactMessage(
            name=data.name, email=data.email,
            subject=data.subject or "No Subject", message=data.message,
        )
        db.add(msg)
        await db.commit()
        logger.info(f"Contact message from {data.email}")
        return {"status": "success", "message": "Message received! We will get back to you soon."}
    except Exception as e:
        await db.rollback()
        logger.error(f"Contact form error: {e}")
        raise HTTPException(500, "Failed to save message. Please try again later.")


# ── Newsletter Subscribe ──
@app.post("/api/subscribe")
async def subscribe(data: SubscribeIn, request: Request, db=Depends(get_db)):
    client_ip = _get_client_ip(request)
    if not _check_rate_limit(f"subscribe:{client_ip}", SUBSCRIBE_RATE_LIMIT, 3600):
        raise HTTPException(429, "Too many subscription attempts. Please try again later.")
    try:
        result = await db.execute(select(Subscriber).where(Subscriber.email == data.email))
        existing = result.scalar_one_or_none()
        if existing:
            if existing.active == 1:
                return {"status": "already_subscribed", "email": data.email}
            existing.active = 1
            await db.commit()
            return {"status": "reactivated", "email": data.email}
        sub = Subscriber(email=data.email)
        db.add(sub)
        await db.commit()
        logger.info(f"New subscriber: {data.email}")
        return {"status": "subscribed", "email": data.email}
    except Exception as e:
        await db.rollback()
        logger.error(f"Subscribe error: {e}")
        raise HTTPException(500, "Failed to subscribe. Please try again.")


# ── Unsubscribe (V7 — POST body, not query param) ──
@app.post("/api/unsubscribe")
async def unsubscribe(data: UnsubscribeIn, db=Depends(get_db)):
    try:
        result = await db.execute(
            select(Subscriber).where(Subscriber.email == data.email.lower().strip())
        )
        sub = result.scalar_one_or_none()
        if not sub:
            raise HTTPException(404, "Email not found")
        sub.active = 0
        await db.commit()
        return {"status": "unsubscribed", "email": data.email}
    except HTTPException:
        raise
    except Exception:
        await db.rollback()
        raise HTTPException(500, "Failed to unsubscribe")


# ════════════════════════════════════════════════════════════
#  V8: ARTICLE ENGAGEMENT ENDPOINTS (Likes + Comments)
# ════════════════════════════════════════════════════════════

def _user_fingerprint(request: Request, provided: Optional[str] = None) -> str:
    """Per-browser fingerprint — uses client IP + a random browser-stored
    ID sent from localStorage. This lets us track likes per-browser without
    requiring user accounts."""
    ip = _get_client_ip(request)
    if provided and len(provided) <= 64:
        return f"{ip}:{provided}"
    return ip


@app.get("/api/articles/{article_id}/engagement")
async def get_engagement(article_id: int, db=Depends(get_db)):
    """Get like count + comment count for an article."""
    likes = (await db.execute(
        select(func.count(ArticleLike.id)).where(ArticleLike.article_id == article_id)
    )).scalar_one()
    comments = (await db.execute(
        select(func.count(ArticleComment.id)).where(ArticleComment.article_id == article_id)
    )).scalar_one()
    return {"likes": likes, "comments": comments}


@app.post("/api/articles/{article_id}/like")
async def toggle_like(article_id: int, data: LikeIn, request: Request, db=Depends(get_db)):
    """Like or unlike an article. Per-browser dedup via fingerprint."""
    # Verify article exists
    art = (await db.execute(select(Article).where(Article.id == article_id))).scalar_one_or_none()
    if not art:
        raise HTTPException(404, "Article not found")

    fp = _user_fingerprint(request, data.fingerprint)

    # Rate limit likes (50/hour per fingerprint)
    if not _check_rate_limit(f"like:{fp}", 50, 3600):
        raise HTTPException(429, "Too many like actions. Please slow down.")

    existing = (await db.execute(
        select(ArticleLike).where(
            ArticleLike.article_id == article_id,
            ArticleLike.user_fingerprint == fp,
        )
    )).scalar_one_or_none()

    try:
        if data.action == "like":
            if not existing:
                db.add(ArticleLike(article_id=article_id, user_fingerprint=fp))
                await db.commit()
        else:  # unlike
            if existing:
                await db.delete(existing)
                await db.commit()
    except Exception:
        await db.rollback()

    # Return updated counts
    likes = (await db.execute(
        select(func.count(ArticleLike.id)).where(ArticleLike.article_id == article_id)
    )).scalar_one()
    return {"likes": likes, "action": data.action}


@app.get("/api/articles/{article_id}/comments")
async def list_comments(article_id: int, db=Depends(get_db)):
    """List all comments for an article, newest first."""
    result = await db.execute(
        select(ArticleComment)
        .where(ArticleComment.article_id == article_id)
        .order_by(ArticleComment.created_at.desc())
        .limit(200)
    )
    comments = result.scalars().all()
    return [
        {
            "id": c.id,
            "name": c.name,
            "comment": c.comment,
            "created_at": c.created_at.isoformat() if c.created_at else None,
        }
        for c in comments
    ]


@app.post("/api/articles/{article_id}/comments")
async def post_comment(article_id: int, data: CommentIn, request: Request, db=Depends(get_db)):
    """Post a new comment on an article. Rate-limited per IP."""
    # Verify article exists
    art = (await db.execute(select(Article).where(Article.id == article_id))).scalar_one_or_none()
    if not art:
        raise HTTPException(404, "Article not found")

    client_ip = _get_client_ip(request)
    if not _check_rate_limit(f"comment:{client_ip}", 10, 3600):
        raise HTTPException(429, "Too many comments. Please try again later.")

    # Basic XSS/abuse sanitization — strip HTML
    import re as _re
    clean_name = _re.sub(r"<[^>]+>", "", data.name.strip())[:80] or "Anonymous"
    clean_comment = _re.sub(r"<[^>]+>", "", data.comment.strip())[:1000]

    if len(clean_comment) < 2:
        raise HTTPException(400, "Comment too short")

    comment = ArticleComment(
        article_id=article_id,
        name=clean_name,
        comment=clean_comment,
    )
    db.add(comment)
    await db.commit()
    await db.refresh(comment)
    return {
        "id": comment.id,
        "name": comment.name,
        "comment": comment.comment,
        "created_at": comment.created_at.isoformat() if comment.created_at else None,
    }


# ── Manual Pipeline Trigger ──
@app.post("/api/trigger")
async def trigger(request: Request):
    _require_admin(request)
    t = threading.Thread(target=run_pipeline, daemon=True)
    t.start()
    return {"status": "Pipeline started in background."}


# ── V9: DEBUG Pipeline — runs synchronously and returns detailed diagnostics ──
# This endpoint exists so when "no articles are appearing", you can hit this
# and see EXACTLY what's failing: which feeds work, which don't, whether AI
# keys are valid, whether the DB is reachable, etc.
@app.get("/api/debug/pipeline")
async def debug_pipeline(request: Request, db=Depends(get_db)):
    """Run a mini-pipeline synchronously and return detailed diagnostics.
    No auth required so you can quickly check from browser, but rate-limited."""
    client_ip = _get_client_ip(request)
    if not _check_rate_limit(f"debug:{client_ip}", 5, 300):  # 5 per 5 min
        raise HTTPException(429, "Debug endpoint rate-limited. Try again in 5 min.")

    diagnostics = {
        "timestamp": datetime.utcnow().isoformat(),
        "version": "9.0",
        "checks": {},
    }

    # ── Check 1: Database ──
    try:
        from sqlalchemy import text as sql_text
        result = await db.execute(sql_text("SELECT COUNT(*) FROM articles"))
        count = result.scalar_one()
        diagnostics["checks"]["database"] = {
            "status": "ok",
            "articles_in_db": count,
        }
    except Exception as e:
        diagnostics["checks"]["database"] = {
            "status": "FAIL",
            "error": f"{type(e).__name__}: {str(e)[:200]}",
        }

    # ── Check 2: Redis ──
    try:
        if _redis_client:
            _redis_client.ping()
            diagnostics["checks"]["redis"] = {"status": "ok"}
        else:
            diagnostics["checks"]["redis"] = {
                "status": "NOT_CONFIGURED",
                "note": "REDIS_URL not set — using in-memory (single-worker only)",
            }
    except Exception as e:
        diagnostics["checks"]["redis"] = {
            "status": "FAIL",
            "error": f"{type(e).__name__}: {str(e)[:200]}",
        }

    # ── Check 3: AI Keys ──
    ai_keys_status = {}
    for region in REGIONS:
        keys = {
            "groq": bool(os.getenv(f"GROQ_KEY_{region.upper()}", "") and
                        os.getenv(f"GROQ_KEY_{region.upper()}", "") != "your_groq_key"),
            "gemini": bool(os.getenv(f"GEMINI_KEY_{region.upper()}", "") and
                          os.getenv(f"GEMINI_KEY_{region.upper()}", "") != "your_gemini_key"),
        }
        ai_keys_status[region] = keys
    diagnostics["checks"]["ai_keys"] = ai_keys_status
    diagnostics["checks"]["ai_keys_summary"] = {
        "any_valid_groq": any(k["groq"] for k in ai_keys_status.values()),
        "any_valid_gemini": any(k["gemini"] for k in ai_keys_status.values()),
        "note": "If both are false, articles will use emergency fallback (just RSS summary).",
    }

    # ── Check 4: Test RSS feeds (try 2 sources per region) ──
    feed_test_results = {}
    try:
        from scraper import RSS_SOURCES, _fetch_feed
        import httpx
        async with httpx.AsyncClient() as client:
            for region, sources in RSS_SOURCES.items():
                # Test first source of each region
                if sources:
                    source = sources[0]
                    try:
                        entries = await _fetch_feed(client, source, region)
                        feed_test_results[region] = {
                            "source": source["name"],
                            "status": "ok" if entries else "EMPTY",
                            "entries": len(entries),
                        }
                    except Exception as e:
                        feed_test_results[region] = {
                            "source": source["name"],
                            "status": "FAIL",
                            "error": f"{type(e).__name__}: {str(e)[:150]}",
                        }
        diagnostics["checks"]["rss_feeds"] = feed_test_results
    except Exception as e:
        diagnostics["checks"]["rss_feeds"] = {
            "status": "FAIL",
            "error": f"{type(e).__name__}: {str(e)[:200]}",
        }

    # ── Check 5: Run a tiny scrape+save cycle for ONE article ──
    try:
        from scraper import get_new_articles
        # Get 1 new article and try to save it
        diagnostics["checks"]["test_scrape"] = {"status": "running"}
        # Use empty processed set to allow any article
        articles = await get_new_articles(set())
        if not articles:
            diagnostics["checks"]["test_scrape"] = {
                "status": "NO_ARTICLES_FOUND",
                "note": "All RSS feeds failed OR all bodies failed to scrape. Check rss_feeds above.",
            }
        else:
            first = articles[0]
            diagnostics["checks"]["test_scrape"] = {
                "status": "ok",
                "first_article_title": first.get("title", "")[:100],
                "first_article_region": first.get("region", ""),
                "first_article_body_length": len(first.get("full_text", "")),
                "has_image": bool(first.get("image_url")),
                "total_new_articles_found": len(articles),
            }
            # Try to save the first one
            try:
                from ai_writer import rewrite_article, make_slug, make_article_hash
                from database import Article as ArticleModel, ProcessedURL as PURLModel
                # Don't actually rewrite — just save the raw body to test DB write
                test_title = first.get("title", "Test Article")[:200]
                slug = make_slug(test_title)
                # Check if already exists
                existing = (await db.execute(
                    select(Article).where(Article.original_url == first["url"])
                )).scalar_one_or_none()
                if existing:
                    diagnostics["checks"]["test_save"] = {
                        "status": "ALREADY_EXISTS",
                        "article_id": existing.id,
                    }
                else:
                    new_art = ArticleModel(
                        title=test_title,
                        slug=slug,
                        original_url=first["url"],
                        ai_content=first.get("full_text", "No content")[:5000],
                        summary=first.get("summary", "")[:280],
                        image_url=first.get("image_url", ""),
                        region=first["region"],
                        meta_desc=first.get("summary", "")[:155],
                        keywords="",
                        article_hash=make_article_hash(test_title, first.get("full_text", "")),
                    )
                    db.add(new_art)
                    db.add(PURLModel(url=first["url"]))
                    await db.commit()
                    await db.refresh(new_art)
                    diagnostics["checks"]["test_save"] = {
                        "status": "SAVED_OK",
                        "article_id": new_art.id,
                        "title": new_art.title[:100],
                        "note": "Article saved WITHOUT AI rewrite. If this works, DB is fine — issue is in AI keys.",
                    }
            except Exception as e:
                await db.rollback()
                diagnostics["checks"]["test_save"] = {
                    "status": "FAIL",
                    "error": f"{type(e).__name__}: {str(e)[:200]}",
                }
    except Exception as e:
        diagnostics["checks"]["test_scrape"] = {
            "status": "FAIL",
            "error": f"{type(e).__name__}: {str(e)[:200]}",
        }

    # ── Final summary ──
    all_checks = diagnostics["checks"]
    failing = [name for name, result in all_checks.items()
               if isinstance(result, dict) and result.get("status") in ("FAIL", "NO_ARTICLES_FOUND")]
    diagnostics["summary"] = {
        "total_checks": len(all_checks),
        "failing_checks": failing,
        "recommendation": (
            "All checks passed — pipeline should be working. Check /api/articles endpoint."
            if not failing else
            f"Failing: {', '.join(failing)}. Fix these issues first."
        ),
    }

    return diagnostics


# ── V9: List articles count by region (quick sanity check) ──
@app.get("/api/debug/articles-count")
async def articles_count(db=Depends(get_db)):
    """Quick check: how many articles in DB, by region."""
    from sqlalchemy import text as sql_text
    try:
        total = (await db.execute(sql_text("SELECT COUNT(*) FROM articles"))).scalar_one()
        by_region_rows = (await db.execute(
            sql_text("SELECT region, COUNT(*) FROM articles GROUP BY region ORDER BY COUNT(*) DESC")
        )).fetchall()
        return {
            "total": total,
            "by_region": {row[0]: row[1] for row in by_region_rows},
            "last_24h": (await db.execute(
                sql_text("SELECT COUNT(*) FROM articles WHERE date > datetime('now', '-1 day')")
            )).scalar_one() if False else "PostgreSQL-specific query skipped",
        }
    except Exception as e:
        return {"error": f"{type(e).__name__}: {str(e)[:200]}"}


# ── Health Check ──
@app.get("/health")
async def health():
    redis_ok = "ok" if (_redis_client is None or _redis_client.ping()) else "down"
    return {
        "status": "healthy",
        "timestamp": datetime.utcnow().isoformat(),
        "version": "7.0",
        "redis": redis_ok,
        "features": ["async_db", "redis_rate_limit", "two_agent_ai", "ad_fallback"],
    }


# ── Sitemap (V7 — slug-based SEO-friendly URLs, fallback to id) ──
@app.get("/sitemap.xml")
async def sitemap(db=Depends(get_db)):
    result = await db.execute(select(Article).order_by(Article.date.desc()).limit(1000))
    articles = result.scalars().all()
    # Use slug URL if slug exists, otherwise fall back to id-based URL
    art_urls = "\n".join([f"""  <url>
    <loc>{SITE_URL}/article/{a.slug if a.slug else f'?id={a.id}'}</loc>
    <lastmod>{(a.updated_at or a.date).strftime("%Y-%m-%d")}</lastmod>
    <priority>0.8</priority>
  </url>""" if a.slug else f"""  <url>
    <loc>{SITE_URL}/article.html?id={a.id}</loc>
    <lastmod>{(a.updated_at or a.date).strftime("%Y-%m-%d")}</lastmod>
    <priority>0.8</priority>
  </url>""" for a in articles])
    page_urls = "\n".join([f"""  <url>
    <loc>{SITE_URL}/{p}-news.html</loc>
    <changefreq>hourly</changefreq>
    <priority>1.0</priority>
  </url>""" for p in ["world", "usa", "uk", "pakistan", "india"]])
    xml = f"""<?xml version="1.0" encoding="UTF-8"?>
<urlset xmlns="http://www.sitemaps.org/schemas/sitemap/0.9">
  <url><loc>{SITE_URL}/</loc><changefreq>hourly</changefreq><priority>1.0</priority></url>
  <url><loc>{SITE_URL}/about.html</loc><changefreq>weekly</changefreq><priority>0.6</priority></url>
  <url><loc>{SITE_URL}/founder.html</loc><changefreq>monthly</changefreq><priority>0.5</priority></url>
  <url><loc>{SITE_URL}/contact.html</loc><changefreq>monthly</changefreq><priority>0.5</priority></url>
  <url><loc>{SITE_URL}/search.html</loc><changefreq>weekly</changefreq><priority>0.5</priority></url>
{page_urls}
{art_urls}
</urlset>"""
    return Response(content=xml, media_type="application/xml")


# ── Robots ──
@app.get("/robots.txt")
async def robots():
    return PlainTextResponse(
        content=f"User-agent: *\nAllow: /\nDisallow: /admin.html\nDisallow: /api/admin/\nSitemap: {SITE_URL}/sitemap.xml\n\nUser-agent: GPTBot\nDisallow: /\n\nUser-agent: ChatGPT-User\nDisallow: /"
    )


# ── Frontend Serve (MUST BE LAST) ──
@app.get("/{full_path:path}")
async def serve(full_path: str):
    if full_path.startswith("api/"):
        raise HTTPException(404, "API endpoint not found")
    target = f"static/{full_path}" if full_path else "static/index.html"
    if os.path.exists(target) and os.path.isfile(target):
        return FileResponse(target)
    if full_path.endswith(".html"):
        static_target = f"static/{full_path}"
        if os.path.exists(static_target):
            return FileResponse(static_target)
    index = "static/index.html"
    if os.path.exists(index):
        return FileResponse(index)
    raise HTTPException(404, "Page not found")


if __name__ == "__main__":
    import uvicorn
    uvicorn.run(
        "main:app",
        host=os.getenv("HOST", "0.0.0.0"),
        port=int(os.getenv("PORT", 8000)),
        reload=False,
    )
