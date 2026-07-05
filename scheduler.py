"""
scheduler.py - SFAAM NEWS V7 (Async Pipeline)
- APScheduler runs the async pipeline on an IntervalTrigger
- Pipeline: scrape → editor agent → journalist agent → dedupe → save
- Overlap prevention via max_instances=1 + coalesce=True
- Failure tracking with webhook alerts after 3 consecutive failures
"""
from __future__ import annotations

import asyncio
import hashlib
import logging
import os
import time
from datetime import datetime
from difflib import SequenceMatcher

from apscheduler.schedulers.background import BackgroundScheduler
from apscheduler.triggers.cron import CronTrigger
from apscheduler.triggers.interval import IntervalTrigger
from sqlalchemy import select

from database import AsyncSessionLocal, Article, ProcessedURL, delete_old_articles
from scraper import get_new_articles
from ai_writer import rewrite_article, make_slug, make_article_hash

logger = logging.getLogger(__name__)
INTERVAL = int(os.getenv("SCRAPE_INTERVAL", "60"))
ARTICLE_DELAY = float(os.getenv("ARTICLE_DELAY", "3"))

# Failure tracking
_FAILURE_COUNT = 0
_MAX_FAILURES = 3
_WEBHOOK_URL = os.getenv("WEBHOOK_URL", "")
_pipeline_stats = {"last_run": None, "last_success": 0, "total_articles": 0}


def _similarity(a: str, b: str) -> float:
    """0.0-1.0 similarity between two strings."""
    return SequenceMatcher(None, a.lower(), b.lower()).ratio()


async def _is_duplicate(title: str, text: str, existing_articles: list[Article], threshold: float = 0.75) -> bool:
    """Check if article is similar to any existing one (title similarity + content hash)."""
    new_hash = make_article_hash(title, text)
    for article in existing_articles:
        if _similarity(title, article.title) >= threshold:
            return True
        if article.article_hash and new_hash == article.article_hash:
            return True
    return False


def _send_alert(message: str) -> None:
    """Send webhook alert on repeated failures."""
    if not _WEBHOOK_URL:
        return
    try:
        import httpx
        httpx.post(_WEBHOOK_URL, json={
            "text": f"[SFAAM NEWS V7 Alert] {message}",
            "timestamp": time.time(),
        }, timeout=10)
    except Exception as e:
        logger.warning(f"Webhook alert failed: {e}")


async def _run_pipeline_async() -> None:
    """Main async pipeline — fetch, rewrite, dedupe, store."""
    global _FAILURE_COUNT, _pipeline_stats
    logger.info("=" * 50)
    logger.info("SFAAM NEWS V7 Pipeline Started")
    logger.info("=" * 50)

    saved = failed = skipped = 0
    async with AsyncSessionLocal() as db:
        try:
            # ── V8: Load processed URLs from last 14 days only ──
            # This fixes "stale articles" — the old code loaded ALL processed URLs
            # ever, so even a fresh re-publish of the same story URL would be
            # skipped forever. Limiting to 14 days lets us re-fetch older URLs
            # if they get republished with new content (very common for news).
            from datetime import datetime, timedelta
            cutoff = datetime.utcnow() - timedelta(days=14)
            result = await db.execute(
                select(ProcessedURL.url).where(ProcessedURL.saved_at >= cutoff)
            )
            processed = {r[0] for r in result.fetchall()}

            # ── Load recent articles for dedupe ──
            recent_result = await db.execute(
                select(Article).order_by(Article.date.desc()).limit(200)
            )
            recent_articles = list(recent_result.scalars().all())

            # ── Scrape (async) ──
            articles = await get_new_articles(processed)
            total = len(articles)
            logger.info(f"Processing {total} articles (processed_urls in last 14d: {len(processed)})...")

            # ── Rewrite + save (sequential — AI rate-limit friendly) ──
            for i, art in enumerate(articles, 1):
                try:
                    logger.info(f"  [{i}/{total}] Rewriting: {art['title'][:50]}...")

                    # Dedupe check
                    if await _is_duplicate(art["title"], art.get("full_text", ""), recent_articles):
                        logger.info(f"  Duplicate skipped: {art['title'][:50]}")
                        skipped += 1
                        continue

                    # Two-agent AI rewrite
                    result_dict = rewrite_article(
                        art["full_text"], art["title"], art["region"]
                    )

                    art_hash = make_article_hash(result_dict["title"], result_dict["body"])
                    new_article = Article(
                        title=result_dict["title"],
                        slug=make_slug(result_dict["title"]),
                        original_url=art["url"],
                        ai_content=result_dict["body"],
                        summary=result_dict["meta_desc"][:280] if result_dict["meta_desc"] else "",
                        image_url=art.get("image_url", ""),
                        region=art["region"],
                        meta_desc=result_dict["meta_desc"],
                        keywords=result_dict["keywords"],
                        article_hash=art_hash,
                    )
                    db.add(new_article)
                    db.add(ProcessedURL(url=art["url"]))
                    await db.commit()

                    saved += 1
                    recent_articles.insert(0, new_article)
                    recent_articles = recent_articles[:200]
                    logger.info(f"  [{art['region'].upper()}] {result_dict['title'][:50]}")

                    # Rate-limit protection
                    await asyncio.sleep(ARTICLE_DELAY)

                except Exception as e:
                    await db.rollback()
                    failed += 1
                    logger.error(f"  Article failed: {e}")
                    await asyncio.sleep(2)

            if saved > 0:
                _FAILURE_COUNT = 0
                _pipeline_stats["last_success"] = time.time()

            _pipeline_stats["last_run"] = time.time()
            _pipeline_stats["total_articles"] += saved

        except Exception as e:
            await db.rollback()
            logger.error(f"Pipeline error: {e}")
            _FAILURE_COUNT += 1
            if _FAILURE_COUNT >= _MAX_FAILURES:
                _send_alert(f"Pipeline failed {_FAILURE_COUNT} times. Last error: {str(e)[:200]}")

    logger.info("=" * 50)
    logger.info(f"Pipeline Complete: {saved} saved, {failed} failed, {skipped} duplicates skipped")
    logger.info("=" * 50)


def run_pipeline() -> None:
    """Sync entry point for APScheduler — runs the async pipeline in a fresh event loop."""
    try:
        asyncio.run(_run_pipeline_async())
    except RuntimeError:
        # Already inside an event loop (e.g. when triggered manually from FastAPI)
        loop = asyncio.get_event_loop()
        loop.create_task(_run_pipeline_async())


def start_scheduler():
    """Start the background scheduler. Returns the scheduler instance."""
    s = BackgroundScheduler(
        job_defaults={
            "coalesce": True,        # if multiple runs queued, only fire once
            "max_instances": 1,      # never overlap pipeline runs
            "misfire_grace_time": 60,
        }
    )

    s.add_job(
        run_pipeline,
        IntervalTrigger(minutes=INTERVAL),
        id="fetch_news",
        replace_existing=True,
        next_run_time=datetime.now(),  # V8: Run once immediately on startup
    )

    # Midnight cleanup — async-safe via fresh event loop
    async def _cleanup():
        await delete_old_articles()

    def _cleanup_sync():
        try:
            asyncio.run(_cleanup())
        except RuntimeError:
            loop = asyncio.get_event_loop()
            loop.create_task(_cleanup())

    s.add_job(
        _cleanup_sync,
        CronTrigger(hour=0, minute=0),
        id="cleanup",
        replace_existing=True,
    )

    s.start()
    logger.info(f"Scheduler started — fetching news every {INTERVAL} minutes (V8: also runs once on startup)")
    return s
