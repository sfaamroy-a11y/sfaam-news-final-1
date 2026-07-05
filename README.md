# SFAAM NEWS V8 — Major Upgrade

## What's New in V8 (vs V7)

### Bug Fixes Per User Feedback:

**1. ✅ Admin Login Fixed**
- Password restored to: `sfaam46`
- Login was broken in V7 because a new random password was generated

**2. ✅ Logo Background Now Matches Navbar**
- Logo background set to orange (same as `.header`)
- Logo text color changed to white for contrast
- Subtle ring/border for premium "silver logo on navbar" look
- Hover effect with scale animation

**3. ✅ Infinite Scroll on Article Pages**
- Replaced the static "3 related articles" block
- Now loads more articles automatically as the user scrolls down
- Same region as the current article, paginated 8 at a time
- Shows loading spinner + "reached the end" message

**4. ✅ Titles More Creative + Article Length Significantly Increased**
- New HEADLINE RULES in `JOURNALIST_SYSTEM_PROMPT` force titles to be
  substantially DIFFERENT from the source title (different angle, different
  opening words, no more than 3 consecutive matching words)
- Added `headline_style_hint` field in Editor JSON plan (punchy_question,
  bold_statement, narrative_quote, analytical_hook, urgency_alert)
- Editor passes source title to Journalist so it can deliberately avoid copying it
- New LENGTH RULES section with explicit instructions to add legitimate
  journalistic context (historical background, regional implications, etc.)

**5. ✅ Word Count Targets Increased (V8)**
| Source Length | Old Target | V8 Target |
|---------------|-----------|-----------|
| < 150 words   | 1200-1800 | **2000-2800** |
| 150-400 words | 2200-3000 | **3500-4500** |
| 400-800 words | 3500-4500 | **5000-6500** |
| > 800 words   | 3500-5000 | **6500-8000** |

Longer articles = more context = harder for AI detectors to flag = better SEO.

**6. ✅ World News Sources Updated (Per User Request)**
World news now ONLY comes from these 5 premium sources:
- BBC News
- The New York Times
- Reuters
- Al Jazeera
- CNN

**7. ✅ Stale Articles Fixed**
- `processed_urls` table now only loaded for last 14 days (was forever)
  → lets re-published stories get re-fetched with fresh content
- Scheduler now runs pipeline ONCE on startup (`next_run_time=now`)
  → no more waiting up to 60 min for first articles after deploy
- Default `SCRAPE_INTERVAL` reduced from 60 to 30 minutes for fresher content

**8. ✅ Image Extraction Improved (Major Fix)**
- New `_extract_image_from_html()` function tries 5 strategies in order:
  1. Open Graph `og:image` meta tag (most reliable)
  2. Twitter card `twitter:image` meta tag
  3. schema.org `itemprop=image` meta tag
  4. Content-scoped `<img>` selectors (article, main, .article-body, figure, etc.)
  5. First non-icon `<img>` on the page
- New `_absolutize()` function converts relative URLs to absolute
- Skips tracking pixels, icons, logos, avatars, sprites
- Prefers `data-src` (lazy-loaded) over `src`
- Falls back to `srcset` first URL if neither available
- If RSS didn't provide an image, scraper now extracts one from the article page
- This fixes the "no images on world news" issue

**9. ✅ Mobile Navbar Search Fixed**
- Search bar now takes full width below the logo row on mobile
- Larger touch target (12px padding, 16px font to prevent iOS zoom-on-focus)
- Better border radius (12px)
- Cleaner wrap behavior with flexbox `order: 3`

**10. ✅ Like + Comment System Added**
- New DB tables: `ArticleLike`, `ArticleComment`
- New API endpoints:
  - `GET /api/articles/{id}/engagement` — get like + comment counts
  - `POST /api/articles/{id}/like` — like/unlike (per-browser dedup via fingerprint)
  - `GET /api/articles/{id}/comments` — list all comments
  - `POST /api/articles/{id}/comments` — post new comment
- Per-browser like tracking via `localStorage` (no login needed)
- Optimistic UI: like count updates instantly
- Comments have name + text + timestamp, displayed with avatars
- Rate-limited: 50 likes/hour, 10 comments/hour per IP
- HTML sanitization on comments (strips tags, caps length)
- Premium maroon-themed like button with pop animation when liked

### Carried Over from V7:
- ✅ Async PostgreSQL + asyncpg (no more SQLite locks)
- ✅ Redis-backed distributed rate limiting
- ✅ Two-agent AI workflow (Editor + Journalist)
- ✅ AI-detector bypass (burstiness + perplexity + forbidden phrases)
- ✅ ArticleBriefOut model (no ai_content on list endpoints)
- ✅ Smart token management per model
- ✅ Maroon premium newsletter ad-blocker fallback
- ✅ SHA-256 admin auth + Redis session store
- ✅ Full security headers (CSP, X-Frame-Options, etc.)

## File Structure
```
sfaam-news-v8/
├── main.py              # V8 — added like/comment endpoints
├── database.py          # V8 — added ArticleLike + ArticleComment tables
├── scheduler.py         # V8 — 14-day processed_urls window + run-on-startup
├── scraper.py           # V8 — better image extraction + World sources updated
├── ai_writer.py         # V8 — creative headlines + much longer articles
├── requirements.txt
├── runtime.txt
├── .env                 # V8 — password restored to sfaam46, interval 30min
├── .env.example
├── railway.json
├── Procfile
├── README.md
└── static/
    ├── index.html
    ├── article.html     # V8 — infinite scroll + like/comment UI
    ├── search.html
    ├── admin.html
    ├── world-news.html / usa-news.html / uk-news.html
    ├── pakistan-news.html / india-news.html
    ├── about.html / contact.html / founder.html
    ├── privacy.html / terms.html / cookies.html / corrections.html
    ├── manifest.json / logo.png / sw.js
    ├── images/placeholder.jpg
    ├── css/
    │   └── style.css    # V8 — logo styling, mobile search, like/comment CSS
    └── js/
        ├── app.js       # V7 (unchanged in V8)
        └── config.js
```

## Admin Access
- **URL:** `https://your-domain/admin.html`
- **Password:** `sfaam46`

## Deploy on Railway (same as V7)
1. Push to GitHub → Railway → Deploy from GitHub
2. Add PostgreSQL plugin (auto-injects `DATABASE_URL`)
3. Add Redis plugin (auto-injects `REDIS_URL`)
4. Set env vars: `ADMIN_PASSWORD_HASH` (already set), `ADMIN_KEY` (already set), `GROQ_KEY_*` (5 regions), at least 1 `GEMINI_KEY_*`
5. Railway auto-builds + runs `python main.py`
6. Pipeline runs immediately on startup, then every 30 minutes

## API Endpoints (V8)

| Endpoint | Method | Auth | Description |
|----------|--------|------|-------------|
| `/api/articles` | GET | No | List articles (paginated, no ai_content) |
| `/api/articles/trending` | GET | No | Trending articles |
| `/api/articles/{id}` | GET | No | Single article (full content) |
| `/api/article/{slug}` | GET | No | Article by SEO slug |
| `/api/articles/{id}/engagement` | GET | No | **V8 NEW** — like + comment counts |
| `/api/articles/{id}/like` | POST | No | **V8 NEW** — like/unlike article |
| `/api/articles/{id}/comments` | GET | No | **V8 NEW** — list comments |
| `/api/articles/{id}/comments` | POST | No | **V8 NEW** — post comment |
| `/api/search` | GET | No | Search articles |
| `/api/stats` | GET | No | Site statistics |
| `/api/contact` | POST | No | Submit contact form |
| `/api/subscribe` | POST | No | Newsletter subscribe |
| `/api/unsubscribe` | POST | No | Unsubscribe (V7: POST body) |
| `/api/admin/login` | POST | No | Admin login |
| `/api/admin/verify` | GET | Session | Verify session |
| `/api/admin/logout` | POST | Session | Destroy session |
| `/api/admin/contacts` | GET | Session | List contact messages |
| `/api/admin/contacts/{id}/read` | POST | Session | Mark as read |
| `/api/admin/articles` | POST | Session | Publish article |
| `/api/articles/{id}` | DELETE | Admin | Delete article |
| `/api/trigger` | POST | Session | Run pipeline |
| `/health` | GET | No | Health check |
| `/sitemap.xml` | GET | No | XML sitemap (V7: slug-based) |
| `/robots.txt` | GET | No | Blocks GPTBot |
