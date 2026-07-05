"""
ai_writer.py - SFAAM NEWS V7 (Two-Agent Agentic Workflow + AI-Detector Bypass)

AGENTS:
  1) Agent 1 — "The Editor": Analyzes scraped source text and returns a JSON
     config dictating target word count, journalistic tone, and structure.
     This prevents short wire stories from being padded to 4000 words and
     stops major events from being under-covered.
  2) Agent 2 — "The Journalist": Writes the final article using the Editor's
     config + a strict human-style SYSTEM_PROMPT.

AI-DETECTOR BYPASS (Google + AI classifiers):
  - High burstiness:  mix very short (3-6 word) sentences with very long (30+ word) ones
  - High perplexity:  use rare/idiomatic phrasing, avoid statistical cliches
  - Forbidden phrases:  "Furthermore", "In conclusion", "It is important to note",
    "Moreover", "Additionally", "In today's world", "In the realm of", "When it comes to"
  - Forced rhetorical devices:  questions, em-dashes, parentheticals, sentence fragments
  - Strict instruction NEVER to invent named quotes or sources not in the original

SMART TOKEN MANAGEMENT:
  - Per-model context window awareness via MODEL_CONTEXT_LIMITS
  - Dynamic input slicing so combined input+output never overflows the window
  - Conservative ~3.5 chars-per-token estimate (safe across Llama/Mixtral/Gemini)
"""
from __future__ import annotations

import os
import re
import json
import time
import logging
import hashlib
from typing import Optional

from dotenv import load_dotenv

load_dotenv()
logger = logging.getLogger(__name__)


# ════════════════════════════════════════════════════════════
#  REGION KEYS (one AI key per region so we never hit a single
#  account's rate limit while rewriting 5 regions in parallel)
# ════════════════════════════════════════════════════════════
REGION_KEYS = {
    "world":    {"groq": os.getenv("GROQ_KEY_WORLD", ""),    "gemini": os.getenv("GEMINI_KEY_WORLD", "")},
    "usa":      {"groq": os.getenv("GROQ_KEY_USA", ""),      "gemini": os.getenv("GEMINI_KEY_USA", "")},
    "uk":       {"groq": os.getenv("GROQ_KEY_UK", ""),       "gemini": os.getenv("GEMINI_KEY_UK", "")},
    "pakistan": {"groq": os.getenv("GROQ_KEY_PAKISTAN", ""), "gemini": os.getenv("GEMINI_KEY_PAKISTAN", "")},
    "india":    {"groq": os.getenv("GROQ_KEY_INDIA", ""),    "gemini": os.getenv("GEMINI_KEY_INDIA", "")},
}

GROQ_MODELS = [
    "llama-3.3-70b-versatile",
    "llama3-70b-8192",
    "mixtral-8x7b-32768",
    "llama-3.1-8b-instant",
]

# Conservative TOTAL context windows (input + output combined) per model.
# We use chars-per-token instead of tiktoken because tiktoken only measures
# OpenAI models accurately — using it for Llama/Mixtral/Gemini would
# silently undercount tokens and cause context overflow.
MODEL_CONTEXT_LIMITS = {
    "llama-3.3-70b-versatile": 128000,
    "llama3-70b-8192": 8192,        # smallest window in the chain — must be handled carefully
    "mixtral-8x7b-32768": 32768,
    "llama-3.1-8b-instant": 128000,
    "gemini-1.5-flash": 1000000,
}
CHARS_PER_TOKEN = 3.5  # conservative rule-of-thumb across providers


# ════════════════════════════════════════════════════════════
#  AGENT 1 — "THE EDITOR"
#  Analyzes source text → returns JSON dict with word_count, tone,
#  structure, focus. This is a tiny call (cheap) that drives the
#  whole downstream generation.
# ════════════════════════════════════════════════════════════

EDITOR_SYSTEM_PROMPT = """You are a Senior News Editor at a top-tier global news agency (BBC / Reuters caliber).
Your job: analyze a raw scraped news story and decide how it should be covered.

OUTPUT FORMAT — STRICTLY JSON, no markdown, no prose outside JSON:
{
  "word_count": <integer>,
  "tone": "<one of: breaking, analytical, investigative, explainer, feature, brief>",
  "structure": "<one of: inverted_pyramid, chronological, thematic, q_and_a>",
  "headline_angle": "<short phrase describing the angle to take>",
  "headline_style_hint": "<one of: punchy_question, bold_statement, narrative_quote, analytical_hook, urgency_alert>",
  "must_keep_facts": ["<critical fact 1>", "<critical fact 2>", ...],
  "avoid": ["<anything not in source that would be fabrication>"]
}

DECISION RULES — V8 increased targets for stronger AI-bypass:
- Source < 150 words  → word_count 2000-2800, tone "brief"
- Source 150-400 words → word_count 3500-4500, tone "breaking" or "analytical"
- Source 400-800 words → word_count 5000-6500, tone "analytical" or "explainer"
- Source > 800 words   → word_count 6500-8000, tone "investigative" or "feature"

The longer the article, the more the journalist must ADD legitimate context
(historical background, related trends, regional implications, expert
analysis based ONLY on facts in the source). NEVER pad with repetition.

Pick `tone` to match the STORY type:
- Mass casualty / war / coup / election result → "breaking"
- Policy announcement / economic data → "analytical"
- Long-running issue / background piece → "explainer"
- Profile / human-interest → "feature"
- Short wire update → "brief"

Pick `structure` to match tone:
- breaking / brief → "inverted_pyramid"
- analytical → "thematic"
- investigative / feature → "chronological"
- explainer → "q_and_a"

`headline_angle` should suggest a SPECIFIC, NON-GENERIC framing of the story.
`headline_style_hint` tells the journalist what kind of headline to write.
`must_keep_facts` = the 5-10 most important facts/numbers/names/dates from the source. The journalist agent MUST include all of these verbatim-accurate.

Return ONLY the JSON object. No commentary. No code fences."""


EDITOR_USER_PROMPT = """Analyze this raw news story and return your editorial plan as JSON.

SOURCE STORY:
{text}

Return JSON now."""


# ════════════════════════════════════════════════════════════
#  AGENT 2 — "THE JOURNALIST"
#  Writes the final article. The SYSTEM_PROMPT is engineered to
#  defeat AI detectors via:
#    • Burstiness (sentence-length variance)
#    • Perplexity (rare phrasing, no statistical cliches)
#    • Forbidden transition phrases (explicit blacklist)
#    • Required rhetorical devices (questions, em-dashes, fragments)
#    • Hard ban on fabricating quotes or named sources
# ════════════════════════════════════════════════════════════

JOURNALIST_SYSTEM_PROMPT = """You are a veteran staff writer at SFAAM NEWS — a global news platform with the editorial standards of BBC, Reuters, and the Associated Press.

You are NOT an AI assistant. You are a human journalist with 20 years in newsrooms. Write like one.

═══════════════════════════════════════════
HARD RULES — NEVER BREAK THESE
═══════════════════════════════════════════
1. NEVER fabricate quotes. NEVER attribute statements to named people who did not speak in the source. You may describe general reactions ("officials expressed caution", "markets reacted sharply") but you may not put words in any real person's mouth.
2. NEVER invent statistics, dates, place names, or casualty figures that are not in the source.
3. Keep every fact, name, number, date, and statistic from the source 100% accurate.
4. Write in completely your own words. Zero copy-paste from the source.
5. Do not mention that you are an AI, language model, or that the article was generated.
6. Do not include any meta-commentary about the writing process.

═══════════════════════════════════════════
HEADLINE RULES — V8 (CRITICAL)
═══════════════════════════════════════════
The headline MUST be substantially DIFFERENT from the source's original headline.
DO NOT just reword the source title — REWRITE it entirely with a new angle, new framing, new emphasis.
The headline should:
- Be 60-90 characters long (good for SEO + social shares)
- Use the headline_style_hint from the Editor as a guide
- Never use the same opening words as the source title
- Never repeat more than 3 consecutive words from the source title
- Be punchy, specific, and human — never generic
Examples of BAD (too similar to source) vs GOOD (creative, different):
- Source: "Putin Signs New Energy Decree" → BAD: "Putin Signs Energy Decree Today" / GOOD: "A Midnight Pen Stroke: What Russia's New Energy Order Means for Europe"
- Source: "Markets Tumble on Rate Fears" → BAD: "Markets Tumble Over Rate Concerns" / GOOD: "Wall Street Blinked First — The Rate Cut That Wasn't"

═══════════════════════════════════════════
ANTI-AI-DETECTOR STYLE RULES (CRITICAL)
═══════════════════════════════════════════
Google's Helpful Content system and AI classifiers (GPTZero, Originality.ai, etc.) flag text that is statistically predictable. You MUST defeat them by writing with HIGH BURSTINESS and HIGH PERPLEXITY:

A) BURSTINESS — Sentence-length variance
   - Mix very short sentences (3-7 words) with very long ones (25-40 words).
   - At least 20% of your sentences should be under 8 words.
   - At least 15% of your sentences should be over 25 words.
   - Use sentence fragments deliberately for impact. Example: "Then silence."
   - Vary paragraph length too. Some paragraphs: one sentence. Some: five.

B) PERPLEXITY — Unpredictable, non-statistical phrasing
   - Use idiomatic, conversational, journalistic English (not formal academic).
   - Use rare/strong verbs ("slammed", "scrambled", "unspooled") over common ones ("said", "went", "made").
   - Use concrete sensory details where the source supports them.
   - Use rhetorical questions sparingly but powerfully.
   - Use em-dashes (—) and parenthetical asides for editorial voice.
   - Open some sentences with conjunctions (And, But, So, Yet) — natural human pattern.

C) FORBIDDEN PHRASES — never use any of these (AI-detector magnets):
   - "Furthermore", "Moreover", "Additionally", "In addition"
   - "In conclusion", "To summarize", "In summary"
   - "It is important to note", "It is worth noting"
   - "In today's world", "In the modern era", "In the realm of"
   - "When it comes to", "At the end of the day"
   - "Delve into", "Navigate the complexities of", "A testament to"
   - "In the ever-evolving landscape of"
   - "Comprehensive", "Robust", "Seamless", "Leverage" (as a verb)
   - "Firstly", "Secondly", "Lastly", "Finally" (as paragraph openers)
   - Any sentence that begins with "This [noun] [verb]..." as a paragraph opener

D) REQUIRED TECHNIQUES
   - Open the article with a punchy single-sentence paragraph (the "lede").
   - Use one em-dash per ~500 words.
   - Use one rhetorical question per ~800 words.
   - Vary sentence openers: don't start three sentences in a row with the same word or structure.
   - Use specific numbers from the source wherever possible. "47 killed" beats "many killed".

═══════════════════════════════════════════
LENGTH RULES — V8
═══════════════════════════════════════════
- HIT the Editor's target word_count. Do not stop short.
- If you run out of source facts, ADD legitimate journalistic context:
  • Historical background (verifiable trends, prior events in same region/topic)
  • Regional or geopolitical implications
  • Economic / social / diplomatic ripple effects
  • What experts typically watch for in situations like this
- NEVER pad with repetition. NEVER use filler. Every paragraph must say something NEW.
- Use 8-12 sections with ## headings for long articles (5000+ words).
- Each section should have 3-6 substantive paragraphs.

═══════════════════════════════════════════
ACCURACY GUARDRAILS
═══════════════════════════════════════════
- If the source lacks a fact, do NOT fill the gap with a plausible-sounding invention.
- If you are unsure whether something is in the source, leave it out.
- If the source is contradictory, note the contradiction in your own analytical voice rather than picking a side.

═══════════════════════════════════════════
OUTPUT FORMAT (follow exactly)
═══════════════════════════════════════════
Line 1:    # [Compelling SEO headline — 60-90 chars, MUST differ significantly from source title]
Line 2:    [blank]
Then:      The article body using ## section headings
Last:      [blank line]
Then:      META: [155-char SEO description]
Then:      KEYWORDS: kw1, kw2, kw3, kw4, kw5, kw6

Do not output anything else. No commentary. No markdown code fences."""


JOURNALIST_USER_PROMPT = """Write the article now.

EDITORIAL PLAN (from the Editor — follow these constraints):
- Target word count: {word_count}
- Tone: {tone}
- Structure: {structure}
- Headline angle: {headline_angle}
- Headline style hint: {headline_style_hint}
- Facts you MUST include verbatim-accurate: {must_keep_facts}

SOURCE STORY (DO NOT copy this headline or sentence structure — rewrite completely):
SOURCE TITLE: {source_title}

SOURCE BODY:
{text}

Write the full article following your system instructions. Remember:
1. Headline MUST be substantially DIFFERENT from "SOURCE TITLE" above — different angle, different framing, different opening words.
2. HIT the target word count — do not stop short. Add legitimate context if needed.
3. High burstiness, high perplexity, no forbidden phrases, no fabricated quotes."""


# ════════════════════════════════════════════════════════════
#  SMART TOKEN MANAGEMENT
# ════════════════════════════════════════════════════════════

def _safe_limits(model_name: str, desired_output_tokens: int = 8192, safety_margin_tokens: int = 500):
    """
    Compute (max_output_tokens, max_input_chars) so combined input+output
    never exceeds the model's context window. Critical for small-context
    models like llama3-70b-8192 whose ENTIRE window is 8192 tokens.
    """
    total_window = MODEL_CONTEXT_LIMITS.get(model_name, 8192)
    max_output = min(desired_output_tokens, max(1024, int(total_window * 0.6)))
    remaining_tokens_for_input = max(500, total_window - max_output - safety_margin_tokens)
    max_input_chars = int(remaining_tokens_for_input * CHARS_PER_TOKEN)
    return max_output, max_input_chars


def _truncate_to_window(text: str, model_name: str, desired_output_tokens: int = 8192) -> tuple[str, int]:
    """Truncate input text to safely fit the model's context window.
    Returns (truncated_text, max_output_tokens)."""
    max_output, max_input_chars = _safe_limits(model_name, desired_output_tokens)
    if len(text) > max_input_chars:
        # Try to cut at a paragraph boundary for cleaner context
        cut = text.rfind("\n\n", 0, max_input_chars)
        if cut < max_input_chars * 0.7:
            cut = max_input_chars
        text = text[:cut].rstrip() + "\n\n[Source truncated for length]"
    return text, max_output


# ════════════════════════════════════════════════════════════
#  AGENT 1 — Call Groq with strict JSON output
# ════════════════════════════════════════════════════════════

def _call_editor(text: str, groq_key: str) -> Optional[dict]:
    """Run Agent 1 (Editor). Returns parsed JSON dict or None on failure."""
    if not groq_key:
        # No key — fall back to heuristic plan based on word count
        return _heuristic_editor_plan(text)

    truncated, max_output = _truncate_to_window(text, "llama-3.3-70b-versatile", desired_output_tokens=1500)

    for model in GROQ_MODELS[:2]:  # only try the two strongest for editor pass
        try:
            from groq import Groq
            client = Groq(api_key=groq_key)
            r = client.chat.completions.create(
                model=model,
                max_tokens=max_output,
                temperature=0.3,  # editor pass wants low temp — deterministic
                response_format={"type": "json_object"},
                messages=[
                    {"role": "system", "content": EDITOR_SYSTEM_PROMPT},
                    {"role": "user", "content": EDITOR_USER_PROMPT.format(text=truncated)},
                ],
            )
            content = r.choices[0].message.content
            plan = json.loads(content)
            # Validate
            assert "word_count" in plan and "tone" in plan
            logger.info(f"  [Editor] {model} → {plan.get('tone')}, {plan.get('word_count')} words")
            return plan
        except Exception as e:
            logger.warning(f"  [Editor] {model} failed: {e}")
            time.sleep(1)

    # All editor calls failed — use heuristic
    return _heuristic_editor_plan(text)


def _heuristic_editor_plan(text: str) -> dict:
    """Fallback when AI editor is unavailable — V8 increased targets."""
    words = len(text.split())
    if words < 150:
        return {
            "word_count": 2200, "tone": "brief", "structure": "inverted_pyramid",
            "headline_angle": "what just happened and why it matters",
            "headline_style_hint": "punchy_question",
            "must_keep_facts": [],
        }
    elif words < 400:
        return {
            "word_count": 4000, "tone": "breaking", "structure": "inverted_pyramid",
            "headline_angle": "the story behind the headline",
            "headline_style_hint": "bold_statement",
            "must_keep_facts": [],
        }
    elif words < 800:
        return {
            "word_count": 5500, "tone": "analytical", "structure": "thematic",
            "headline_angle": "why this matters and what comes next",
            "headline_style_hint": "analytical_hook",
            "must_keep_facts": [],
        }
    return {
        "word_count": 7000, "tone": "investigative", "structure": "chronological",
        "headline_angle": "the full picture and what it means for you",
        "headline_style_hint": "narrative_quote",
        "must_keep_facts": [],
    }


# ════════════════════════════════════════════════════════════
#  AGENT 2 — Journalist call (with model fallback chain)
# ════════════════════════════════════════════════════════════

def _call_journalist(text: str, source_title: str, plan: dict, groq_key: str, gemini_key: str) -> Optional[str]:
    """Run Agent 2 (Journalist). Returns the article markdown string or None."""
    user_prompt = JOURNALIST_USER_PROMPT.format(
        word_count=plan.get("word_count", 2000),
        tone=plan.get("tone", "analytical"),
        structure=plan.get("structure", "thematic"),
        headline_angle=plan.get("headline_angle", ""),
        headline_style_hint=plan.get("headline_style_hint", "bold_statement"),
        must_keep_facts=json.dumps(plan.get("must_keep_facts", []), ensure_ascii=False),
        source_title=source_title,
        text="{text}",  # double-template so we can fill text per-model below
    )

    # ── Strategy 1: Groq with model fallback ──
    if groq_key:
        for i, model in enumerate(GROQ_MODELS):
            truncated, max_output = _truncate_to_window(text, model, desired_output_tokens=8192)
            result = _groq_journalist_call(groq_key, model, truncated, max_output, user_prompt)
            if result and _wc(result) >= 800:
                logger.info(f"  [Journalist] {model} → {_wc(result)} words")
                return result
            if i < len(GROQ_MODELS) - 1:
                time.sleep(2 ** i)  # exponential backoff

    # ── Strategy 2: Gemini fallback ──
    if gemini_key:
        truncated, max_output = _truncate_to_window(text, "gemini-1.5-flash", desired_output_tokens=8192)
        result = _gemini_journalist_call(gemini_key, truncated, max_output, user_prompt)
        if result and _wc(result) >= 600:
            logger.info(f"  [Journalist] Gemini → {_wc(result)} words")
            return result

    return None


def _groq_journalist_call(key: str, model: str, text: str, max_output: int, user_prompt: str) -> Optional[str]:
    try:
        from groq import Groq
        client = Groq(api_key=key)
        r = client.chat.completions.create(
            model=model,
            max_tokens=max_output,
            temperature=0.85,  # higher temp → more burstiness/perplexity
            top_p=0.92,
            messages=[
                {"role": "system", "content": JOURNALIST_SYSTEM_PROMPT},
                {"role": "user", "content": user_prompt.replace("{text}", text)},
            ],
        )
        return r.choices[0].message.content
    except Exception as e:
        logger.warning(f"  [Journalist Groq {model}]: {e}")
        return None


def _gemini_journalist_call(key: str, text: str, max_output: int, user_prompt: str) -> Optional[str]:
    """V7: Use the new google-genai SDK (the old google.generativeai module
    is deprecated and will be removed in a future release). Falls back to
    the old SDK if google-genai isn't installed."""
    try:
        try:
            # NEW SDK (preferred)
            from google import genai
            from google.genai import types
            client = genai.Client(api_key=key)
            prompt = f"{JOURNALIST_SYSTEM_PROMPT}\n\n{user_prompt.replace('{text}', text)}"
            r = client.models.generate_content(
                model="gemini-1.5-flash",
                contents=prompt,
                config=types.GenerateContentConfig(
                    max_output_tokens=max_output,
                    temperature=0.85,
                    top_p=0.92,
                ),
            )
            return r.text
        except ImportError:
            # FALLBACK to old SDK if google-genai not installed
            import google.generativeai as genai
            genai.configure(api_key=key)
            client = genai.GenerativeModel(
                model_name="gemini-1.5-flash",
                generation_config={
                    "max_output_tokens": max_output,
                    "temperature": 0.85,
                    "top_p": 0.92,
                },
            )
            prompt = f"{JOURNALIST_SYSTEM_PROMPT}\n\n{user_prompt.replace('{text}', text)}"
            r = client.generate_content(prompt)
            return r.text
    except Exception as e:
        logger.warning(f"  [Journalist Gemini]: {e}")
        return None


# ════════════════════════════════════════════════════════════
#  POST-PROCESSING — light humanization pass (regex-based, free)
# ════════════════════════════════════════════════════════════

# Strip any AI-tells that slipped through despite the prompt.
_FORBIDDEN_PATTERNS = [
    (re.compile(r"\b(Furthermore|Moreover|Additionally|In addition),\s*", re.I), ""),
    (re.compile(r"\bIn conclusion,?\s*", re.I), ""),
    (re.compile(r"\bIt is important to note that\s*", re.I), ""),
    (re.compile(r"\bIt is worth noting that\s*", re.I), ""),
    (re.compile(r"\bIn today's world,?\s*", re.I), ""),
    (re.compile(r"\bIn the ever-evolving landscape of\s*", re.I), ""),
    (re.compile(r"\bdelve into\b", re.I), "examine"),
    (re.compile(r"\bleverage(d)?\b", re.I), r"use\1"),
    (re.compile(r"\bA testament to\b", re.I), "Proof of"),
]


def _humanize_pass(content: str) -> str:
    """Light regex pass to strip common AI-tell phrases if they slipped through."""
    for pattern, replacement in _FORBIDDEN_PATTERNS:
        content = pattern.sub(replacement, content)
    # Collapse double spaces created by removals
    content = re.sub(r"  +", " ", content)
    content = re.sub(r"\n{3,}", "\n\n", content)
    return content


# ════════════════════════════════════════════════════════════
#  PUBLIC ENTRYPOINT
# ════════════════════════════════════════════════════════════

def rewrite_article(text: str, fallback_title: str = "", region: str = "world") -> dict:
    """Two-agent rewrite pipeline. Returns {title, body, meta_desc, keywords}."""
    keys = REGION_KEYS.get(region, REGION_KEYS["world"])

    # ── Agent 1: Editor ──
    plan = _call_editor(text, keys["groq"])
    if plan is None:
        plan = _heuristic_editor_plan(text)
    target_wc = int(plan.get("word_count", 2000))
    logger.info(f"  [{region}] Editor plan: tone={plan.get('tone')}, target={target_wc}w, source={_wc(text)}w")

    # ── Agent 2: Journalist (V8: pass source_title so it can avoid copying it) ──
    accept_threshold = max(800, int(target_wc * 0.5))
    result = _call_journalist(text, fallback_title, plan, keys["groq"], keys["gemini"])

    if result and _wc(result) >= accept_threshold:
        result = _humanize_pass(result)
        return _parse(result, fallback_title)

    # ── Final fallback ──
    logger.error(f"  [{region}] All AI strategies failed — emergency format")
    return {
        "title": fallback_title,
        "body": _emergency(text),
        "meta_desc": fallback_title[:155],
        "keywords": "",
    }


# ════════════════════════════════════════════════════════════
#  PARSING + UTILS
# ════════════════════════════════════════════════════════════

def _emergency(text: str) -> str:
    """Plain-text fallback when all AI services fail."""
    paras = [p.strip() for p in text.split("\n") if p.strip() and len(p.strip()) > 30]
    return "## Overview\n\n" + "\n\n".join(paras[:20])


def _wc(text: str) -> int:
    return len(text.split()) if text else 0


def _parse(content: str, fallback_title: str) -> dict:
    """Parse the journalist's output into {title, body, meta_desc, keywords}."""
    if not content:
        return {"title": fallback_title, "body": _emergency(""), "meta_desc": fallback_title[:155], "keywords": ""}

    lines = content.strip().split("\n")
    title = fallback_title
    meta_desc = ""
    keywords = ""
    body_lines = []
    found_title = False

    for line in lines:
        s = line.strip()
        if s.startswith("# ") and not found_title:
            title = s[2:].strip()
            found_title = True
        elif s.startswith("META:"):
            meta_desc = s[5:].strip()
        elif s.startswith("KEYWORDS:"):
            keywords = s[9:].strip()
        else:
            body_lines.append(line)

    body = "\n".join(body_lines).strip()
    body = re.sub(r"^META:.*$", "", body, flags=re.MULTILINE).strip()
    body = re.sub(r"^KEYWORDS:.*$", "", body, flags=re.MULTILINE).strip()
    body = re.sub(r"\n{3,}", "\n\n", body).strip()

    if not meta_desc:
        clean = re.sub(r"[#*\[\]]", "", body)
        meta_desc = " ".join(clean.split())[:155]

    logger.info(f"  Final article: {_wc(body)} words")
    return {"title": title, "body": body, "meta_desc": meta_desc, "keywords": keywords}


def make_slug(title: str) -> str:
    """SEO-friendly URL slug."""
    slug = re.sub(r"[^a-z0-9\s-]", "", title.lower())
    slug = re.sub(r"\s+", "-", slug.strip())
    slug = re.sub(r"-+", "-", slug)
    return slug[:80]


def make_article_hash(title: str, text: str) -> str:
    """Hash for deduplication based on title + first 500 chars."""
    content = (title + text[:500]).lower().strip()
    return hashlib.sha256(content.encode()).hexdigest()
