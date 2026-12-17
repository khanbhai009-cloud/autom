"""
mastermind/product_router.py — Pinteresto V4 Phase 1: Product Router

Decides, at pin-creation time, which digital product (if any) a new pin
should carry as its Pinterest destination link:

    garden pin  -> Dream Garden Makeover Kit   ($15, Gumroad)
    decor pin   -> Home Decor Styling Kit      ($15, Gumroad)
    no clear fit -> NO destination (pin posts clean — by design)

WHY (owner's logic, 29 Oct 2026): Pinterest is post-and-forget. A pin takes
1-2 months to earn impressions, and ~600 new pins will be created in that
window — retroactively hand-linking pins can never scale, so the decision
must happen inside the pipeline, at creation time. Forcing a product onto a
non-matching pin hurts conversion and Pinterest's relevance signal, so
"none" is a first-class outcome, not a failure.

PRODUCT SOURCE OF TRUTH = GOOGLE SHEETS (owner does NOT use Firebase).
The owner lists a product on Gumroad, then adds ONE row to the `Products`
tab of the automation spreadsheet:

    product_id | name | url | price | description | keywords | cta | active

- `description` is the product guide — the LLM judge analyses each pin
  against these descriptions to decide the match.
- `keywords` (comma separated) feed the zero-cost rule scorer.
- Decisions are logged to the `Product_Router_Log` sheet tab.
Both tabs are auto-created (and Products seeded with the two live kits) by
sheets/setup.py at startup. If the sheet is unreachable or empty, the
router falls back to the two built-in kits below, so a Sheets hiccup can
never stop pins from posting.

DECISION FLOW (cheapest first, LLM only when needed):
  1. Rule scoring over title/description/visual_prompt/board/tags.
  2. Clear rule winner (confidence >= threshold) -> decided, zero LLM cost.
  3. Ambiguous -> LLM judge: Groq gpt-oss-20b -> Gemini. The judge reads
     the product descriptions from the sheet and returns product +
     confidence. (qwen is reserved for task execution per owner, 29 Oct.)
  4. Final confidence < threshold (default 0.70) -> none (clean pin).

Scope: Account 1 (HomeDecor) only — the kits are home/garden products;
Account 2 (Tech) always routes to none.

Env knobs (all optional):
  PRODUCT_ROUTER_ENABLED   master switch (default "true")
  PRODUCT_ROUTER_THRESHOLD min confidence to attach a link (default "0.70")
  ROUTER_LLM_ENABLED       allow the LLM judge step (default "true")
  ROUTER_JUDGE_MODEL       Groq judge model (default "openai/gpt-oss-20b")
  PRODUCT_ROUTER_UTM       append utm params (default "false" — clean URLs,
                           exactly as the verified hand-linked pins)
  PRODUCT_GARDEN_URL / PRODUCT_DECOR_URL   fallback-kit URL overrides
  PRODUCT_PROMPT_PACK_URL                  prompt-pack URL (garden/scenery themes)
"""

import hashlib
import json
import logging
import os
import re
import time
from datetime import datetime
from typing import Optional

logger = logging.getLogger(__name__)

# ── Config ────────────────────────────────────────────────────────────────────
try:
    from config import PRODUCT_DECOR_URL, PRODUCT_GARDEN_URL, PRODUCT_PROMPT_PACK_URL
except Exception:  # config not updated yet / import context — use live defaults
    PRODUCT_GARDEN_URL = os.getenv(
        "PRODUCT_GARDEN_URL", "https://cozycanvasstudio.gumroad.com/l/nmkawd"
    )
    PRODUCT_DECOR_URL = os.getenv(
        "PRODUCT_DECOR_URL", "https://cozycanvasstudio.gumroad.com/l/ictsf"
    )
    PRODUCT_PROMPT_PACK_URL = os.getenv(
        "PRODUCT_PROMPT_PACK_URL", "https://cozycanvasstudio.gumroad.com/l/igopxj"
    )

# Saare switches config.py ke ek section me hain ("SAARE ON/OFF SWITCHES")
# — wahi se padho. Fallback sirf is liye hai ki ye module akele bhi chal sake.
try:
    from config import (
        PRODUCT_ROUTER_ENABLED as ROUTER_ENABLED,
        PRODUCT_ROUTER_THRESHOLD as ROUTER_THRESHOLD,
        PRODUCT_ROUTER_UTM as ROUTER_UTM_ENABLED,
        ROUTER_JUDGE_MODEL,
        ROUTER_LLM_ENABLED,
    )
except Exception:
    ROUTER_ENABLED = os.getenv("PRODUCT_ROUTER_ENABLED", "true").strip().lower() in (
        "1", "true", "yes", "on",
    )
    ROUTER_THRESHOLD = float(os.getenv("PRODUCT_ROUTER_THRESHOLD", "0.70"))
    ROUTER_LLM_ENABLED = os.getenv("ROUTER_LLM_ENABLED", "true").strip().lower() in (
        "1", "true", "yes", "on",
    )
    ROUTER_JUDGE_MODEL = os.getenv("ROUTER_JUDGE_MODEL", "openai/gpt-oss-20b")
    ROUTER_UTM_ENABLED = os.getenv("PRODUCT_ROUTER_UTM", "false").strip().lower() in (
        "1", "true", "yes", "on",
    )
PRODUCTS_SHEET_TAB = "Products"
ROUTER_LOG_TAB = "Product_Router_Log"
_PRODUCTS_CACHE_TTL = 900  # 15 min — a new sheet row goes live within this

# ── Fallback registry (used only if the Products sheet is empty/unreachable) ──
# signals: phrase -> weight. Multi-word phrases are the strongest signal (3),
# single topical words medium (2), weak context words (1).
_FALLBACK_PRODUCTS: dict = {
    "garden_kit": {
        "name": "Dream Garden Makeover Kit",
        "price": 15,
        "url": PRODUCT_GARDEN_URL,
        "blurb": (
            "A printable workbook for planning a dream garden makeover: "
            "layouts, planting zones, cottage-garden styling and step-by-step "
            "planning pages for gardens, backyards, balconies and porches."
        ),
        "signals": {
            "cottage garden": 3, "garden makeover": 3, "garden design": 3,
            "dream garden": 3, "backyard garden": 3, "balcony garden": 3,
            "garden path": 3, "garden swing": 3, "flower garden": 3,
            "garden gate": 3, "garden plan": 3, "kitchen garden": 3,
            "garden": 2, "backyard": 2, "balcony": 2, "porch": 2,
            "patio": 2, "flower bed": 2, "flowerbed": 2, "planting": 2,
            "greenhouse": 2, "terrace garden": 2, "courtyard": 1,
            "bloom": 1, "blossom": 1, "roses": 1, "hydrangea": 1,
            "lavender": 1, "climbing plants": 1, "potted plants": 1,
        },
        "ctas": [
            "Love this garden look? Plan your own step-by-step with the Dream Garden Makeover Kit — link below 🌿",
            "Want a garden like this? The Dream Garden Makeover Kit walks you through the full plan — tap the link 🌸",
            "Save this for your garden plans — and grab the Dream Garden Makeover Kit (link below) to plan it properly ✨",
            "This look starts with a plan. Get the Dream Garden Makeover Kit via the link and design yours 🌼",
        ],
    },
    "decor_kit": {
        "name": "Home Decor Styling Kit",
        "price": 15,
        "url": PRODUCT_DECOR_URL,
        "blurb": (
            "A printable workbook for styling cozy home interiors: room-by-room "
            "styling formulas, colour palettes, layout and finishing touches "
            "for bedrooms, living rooms and cozy corners."
        ),
        "signals": {
            "living room": 3, "bedroom decor": 3, "home decor": 3,
            "room makeover": 3, "interior styling": 3, "cozy corner": 3,
            "reading nook": 3, "bedroom styling": 3, "small space styling": 3,
            "gallery wall": 3, "room styling": 3,
            "bedroom": 2, "interior": 2, "decor": 2, "styling": 2,
            "makeover": 1, "boho": 2, "pastel room": 2, "vanity": 2,
            "bookshelf styling": 2, "coffee table": 1, "sofa": 1,
            "curtains": 1, "bedding": 1, "cushion": 1, "apartment decor": 2,
            "kitchen decor": 2, "dining room": 2,
        },
        "ctas": [
            "Love this look? Style it room-by-room with the Home Decor Styling Kit — link below 🏡",
            "Want your room to feel like this? The Home Decor Styling Kit has the formulas — tap the link ✨",
            "Save this inspo — and get the Home Decor Styling Kit (link below) to recreate the look step-by-step 🛋️",
            "This vibe is a formula, not luck. Grab the Home Decor Styling Kit via the link and style yours 🤍",
        ],
    },
}

# Pins whose job is traffic/trust, not selling (nature/scenery is this
# account's strongest save-driver). Strong traffic signals + weak product
# signals => route to none. Christmas/seasonal pins were deliberately left
# unlinked by hand on 29 Oct — same rule here.
TRAFFIC_SIGNALS = {
    "mountain": 2, "ocean": 2, "sea view": 2, "landscape": 2, "waterfall": 2,
    "sunset view": 2, "scenic": 2, "nature view": 2, "lake": 1, "forest": 1,
    "valley": 1, "freedom": 1, "wanderlust": 1, "travel": 1, "sky": 1,
    "christmas": 2, "halloween": 2, "xmas": 2,
}


# ── Pin → Blog mapping (owner, 1 Nov 2026) ────────────────────────────────────
# The 4 funnel blog posts live on the Cozy Canvas site. A pin whose prompt
# THEME (the Prompts_Master row's theme, carried on strategy["theme"] by
# node_cmo) matches one of them links to that post — this WINS over the
# product routing below: a Bedroom pin's job is the blog funnel now, not a
# kit. Any other theme (Kitchen, Bathroom, Balcony, Cozy nook, Seasonal,
# ...) falls through to the normal product routing, unchanged.
#
# Garden/Scenery → Prompt Pack (owner, 2 Nov 2026): Garden and Scenery
# themes used to post linkless (reach-only). The owner then listed his
# prompt library on Gumroad (350 prompts — the exact verified count,
# never round it up) and ordered these pins to carry the pack instead:
# "khaali jaane se achha hai kuch rhe." This still overrides the Garden
# Kit the product rules would have picked for a garden-flavoured pin.
BLOG_BASE_URL = "https://pinteresto.vercel.app"

_THEME_BLOG_POSTS = {
    "bedroom":     "/blog/top-bedroom-products",
    "living room": "/blog/top-living-room-products",
    "vanity":      "/blog/top-vanity-products",
    "desk":        "/blog/cozy-desk-setup-finds",
}

# Desk themes in Prompts_Master come as "Desk: Cozy / study / workspace"
# and "Desk: Gaming setup" — the "desk" prefix catches both; the extra
# stems cover a plain "Gaming"/"Study" style theme name if one appears.
_DESK_THEME_STEMS = ("cozy desk", "gaming", "study", "workspace")

# Garden/scenery themes carry the Prompt Pack (see note above). These
# stems match the real Prompts_Master theme values: "Garden / cottage
# scenery" (49 rows) and "Scenery (no purchasable decor)" (20 rows).
_PROMPT_PACK_THEME_STEMS = ("garden", "scenery")

# The pack: 350 copy-paste prompts (303 home decor & garden + 47 tech &
# workspace) — the same library these pins' images are generated from.
# CTAs follow the kit pattern: honest copy, the pin's destination link is
# the "link below" (agent.py appends the CTA to the description).
PROMPT_PACK_CTAS = [
    "Want to create this image yourself? It started as one prompt from my library — get all 350 ready-to-use prompts for realistic home decor & garden images, link below 🌱",
    "This pin began as a single prompt. My full library has 350 ready-to-use prompts for realistic home decor & garden images — grab the pack, link below ✨",
    "Love this look? Create your own version — 350 ready-to-use prompts for realistic home decor & garden images, link below 🌿",
]


def _normalize_theme(theme) -> str:
    """Sheet theme values vary in case/spacing — compare on a clean form."""
    return " ".join(str(theme or "").strip().lower().split())


def _theme_blog_decision(theme) -> Optional[dict]:
    """
    Map a Prompts_Master theme to its blog decision.

    Returns {"kind": "blog", "url": ..., "slug": ...} for a mapped theme,
    {"kind": "prompt_pack", ...} for a garden/scenery theme, or None when
    the theme is unmapped (caller falls through to product routing).
    """
    t = _normalize_theme(theme)
    if not t:
        return None
    for stem in _PROMPT_PACK_THEME_STEMS:
        if t.startswith(stem):
            return {"kind": "prompt_pack", "url": PRODUCT_PROMPT_PACK_URL, "slug": stem}
    if t.startswith("desk") or t in _DESK_THEME_STEMS:
        return {
            "kind": "blog",
            "url": BLOG_BASE_URL + _THEME_BLOG_POSTS["desk"],
            "slug": "desk",
        }
    for name, path in _THEME_BLOG_POSTS.items():
        if name == "desk":
            continue
        if t == name or t.startswith(name + " ") or t.startswith(name + "/"):
            return {
                "kind": "blog",
                "url": BLOG_BASE_URL + path,
                "slug": name.replace(" ", "-"),
            }
    return None


# ── Trend pin → Blog mapping (owner, 1 Nov 2026; New Year added 12 Nov 2026) ──
# Trend pins never carry a Prompts_Master theme — trend_cmo stamps the
# Trend_Prompts row's trend name on strategy["trend"] instead. Christmas
# and New Year trend pins link to their seasonal posts on the site; every
# other trend value (halloween, ...) is unmapped here and falls through to
# the normal routing, exactly as before this mapping existed.
# Keys are the NORMALIZED trend names (_normalize_theme: lowercase, single
# spaces) — the sheet stamps "New Year", so the key is "new year".
_TREND_BLOG_POSTS = {
    "christmas": {"path": "/blog/christmas-decor-finds", "slug": "christmas-decor-finds"},
    "new year": {"path": "/blog/new-year-home-reset-essentials", "slug": "new-year-home-reset-essentials"},
}


def _trend_blog_decision(trend) -> Optional[dict]:
    """
    Map a Trend_Prompts trend name to its blog decision.

    Returns {"kind": "blog", "url": ..., "slug": ...} for a mapped trend,
    or None when the trend is unmapped (caller falls through to product
    routing). Same clean-form compare as themes (_normalize_theme), so
    "Christmas" and "christmas" are the same trend.
    """
    t = _normalize_theme(trend)
    if not t:
        return None
    entry = _TREND_BLOG_POSTS.get(t)
    if entry is None:
        return None
    return {"kind": "blog", "url": BLOG_BASE_URL + entry["path"], "slug": entry["slug"]}


# ── Product loading: Google Sheets first, built-in fallback second ────────────

_products_cache: dict = {"loaded_at": 0.0, "products": None}


def _slugify(text: str) -> str:
    slug = re.sub(r"[^a-z0-9]+", "_", str(text).lower()).strip("_")
    return slug or "product"


def _products_from_sheet() -> Optional[dict]:
    """Read active products from the `Products` sheet tab. None on any issue."""
    try:
        from sheets.base import _open_worksheet, _throttled_read

        records = _throttled_read(lambda: _open_worksheet(PRODUCTS_SHEET_TAB).get_all_records())
    except Exception as e:
        logger.warning(f"⚠️ [Router] Products sheet read failed ({e}) — using built-in kits")
        return None

    products: dict = {}
    for row in records or []:
        active = str(row.get("active", "true")).strip().lower()
        if active in ("false", "0", "no", "off"):
            continue
        url = str(row.get("url", "")).strip()
        name = str(row.get("name", "")).strip()
        if not url.startswith("http") or not name:
            continue
        pid = _slugify(row.get("product_id") or name)
        keywords = [k.strip().lower() for k in str(row.get("keywords", "")).split(",") if k.strip()]
        signals = {kw: (3 if " " in kw else 2) for kw in keywords}
        cta = str(row.get("cta", "")).strip()
        try:
            price = float(row.get("price") or 0) or None
        except (TypeError, ValueError):
            price = None
        products[pid] = {
            "name": name,
            "price": price,
            "url": url,
            "blurb": str(row.get("description", "")).strip() or name,
            "signals": signals,
            "ctas": [cta] if cta else [f"Love this look? Get the {name} — link below ✨"],
        }

    if not products:
        logger.info("🧭 [Router] Products sheet empty — using built-in kits")
        return None
    logger.info(f"🧭 [Router] Loaded {len(products)} products from Sheets: {list(products)}")
    return products


def invalidate_products_cache() -> None:
    """Force the next route_product() call to re-read the Products sheet.
    Called by product_routes when the owner adds/toggles a product via the
    app, so a new product goes live immediately instead of within the TTL."""
    _products_cache["loaded_at"] = 0.0
    _products_cache["products"] = None


def get_products() -> dict:
    """Sheet products (cached 15 min) or the built-in fallback kits."""
    now = time.monotonic()
    if _products_cache["products"] is None or (now - _products_cache["loaded_at"]) > _PRODUCTS_CACHE_TTL:
        _products_cache["products"] = _products_from_sheet() or _FALLBACK_PRODUCTS
        _products_cache["loaded_at"] = now
    return _products_cache["products"]


# ── Text + rule scoring ───────────────────────────────────────────────────────

def _pin_text(strategy: dict) -> str:
    parts = [
        str(strategy.get("title", "")),
        str(strategy.get("description", "")),
        str(strategy.get("visual_prompt", "")),
        str(strategy.get("board_name", "")),
        str(strategy.get("niche", "")),
        str(strategy.get("alt_text", "")),
        " ".join(str(t) for t in (strategy.get("tags") or [])),
        " ".join(str(t) for t in (strategy.get("board_keywords") or [])),
    ]
    return " ".join(parts).lower()


def _score_signals(text: str, signals: dict) -> tuple[int, list]:
    points, hits = 0, []
    for phrase, weight in signals.items():
        if re.search(r"(?<![a-z])" + re.escape(phrase) + r"(?![a-z])", text):
            points += weight
            hits.append(phrase)
    return points, hits


def _rule_confidence(winner_pts: int, margin: int, traffic_pts: int) -> float:
    """Map rule points to a calibrated-ish confidence in [0, 0.95]."""
    conf = 0.45 + 0.06 * winner_pts + 0.04 * margin
    if traffic_pts >= 3:
        conf -= 0.15  # strong scenery/seasonal pull — demand real product fit
    return max(0.0, min(0.95, conf))


def _destination_url(products: dict, product_id: str) -> str:
    url = products[product_id]["url"]
    if ROUTER_UTM_ENABLED:
        sep = "&" if "?" in url else "?"
        url = f"{url}{sep}utm_source=pinterest&utm_medium=pin&utm_campaign={product_id}"
    return url


def _pick_cta(products: dict, product_id: str, seed_text: str) -> str:
    ctas = products[product_id]["ctas"]
    idx = int(hashlib.md5(seed_text.encode("utf-8")).hexdigest(), 16) % len(ctas)
    return ctas[idx]


def _result(products: dict, product_id: Optional[str], confidence: float,
            method: str, reason: str, seed_text: str) -> dict:
    if not product_id:
        return {
            "product_id": "",
            "destination_url": "",
            "product_confidence": round(confidence, 2),
            "product_method": method,
            "product_reason": reason,
            "product_cta": "",
        }
    return {
        "product_id": product_id,
        "destination_url": _destination_url(products, product_id),
        "product_confidence": round(confidence, 2),
        "product_method": method,
        "product_reason": reason,
        "product_cta": _pick_cta(products, product_id, seed_text),
    }


# ── LLM judge (only for ambiguous pins) ───────────────────────────────────────
# The judge analyses the pin against the product DESCRIPTIONS (guides) from
# the sheet — exactly the owner's flow: list on Gumroad, put URL + guide in
# the sheet, LLM matches pins to products from the description.

_JUDGE_PROMPT = """You are the product router for a Pinterest home-decor account.
The seller's digital products are:
{product_lines}

PIN:
title: {title}
description: {description}
visual_prompt: {visual_prompt}
board: {board}

Decide which product this pin's audience would genuinely want, based on the
product descriptions above. If none fits clearly (e.g. pure nature/scenery,
seasonal, unrelated), answer none — a wrong link is worse than no link.
Reply with ONLY this JSON: {{"product": "<product_id>"|"none", "confidence": 0.0-1.0, "reason": "one short line"}}"""


def _judge_groq(prompt: str, model: str) -> Optional[dict]:
    api_key = os.environ.get("GROQ_API_KEY")
    if not api_key:
        return None
    from groq import Groq

    client = Groq(api_key=api_key)
    resp = client.chat.completions.create(
        model=model,
        messages=[{"role": "user", "content": prompt}],
        temperature=0.1,
        max_tokens=800,  # gpt-oss are reasoning models — leave room to finish
        response_format={"type": "json_object"},
    )
    return json.loads(resp.choices[0].message.content)


def _judge_gemini(prompt: str) -> Optional[dict]:
    api_key = os.environ.get("GEMINI_API_KEY") or os.environ.get("GEMINI_API_KEY_2")
    if not api_key:
        return None
    from google import genai as _genai
    from google.genai import types as _gtypes

    client = _genai.Client(api_key=api_key)
    resp = client.models.generate_content(
        model=os.getenv("GEMINI_CMO_MODEL", "gemini-3.8-flash"),
        contents=prompt,
        config=_gtypes.GenerateContentConfig(
            temperature=0.1,
            max_output_tokens=500,
            response_mime_type="application/json",
        ),
    )
    return json.loads(resp.text.strip())


def _llm_judge(strategy: dict, products: dict) -> Optional[dict]:
    product_lines = "\n".join(
        f"- {pid}: {p['name']} — {p['blurb']}" for pid, p in products.items()
    )
    prompt = _JUDGE_PROMPT.format(
        product_lines=product_lines,
        title=str(strategy.get("title", ""))[:120],
        description=str(strategy.get("description", ""))[:300],
        visual_prompt=str(strategy.get("visual_prompt", ""))[:300],
        board=str(strategy.get("board_name", ""))[:80],
    )
    chain = [
        (f"groq:{ROUTER_JUDGE_MODEL}", lambda: _judge_groq(prompt, ROUTER_JUDGE_MODEL)),
        ("gemini", lambda: _judge_gemini(prompt)),
    ]
    for label, call in chain:
        try:
            verdict = call()
            if verdict and verdict.get("product") in (set(products) | {"none"}):
                logger.info(f"🧭 [Router] LLM judge ({label}): {verdict}")
                return {
                    "product": verdict["product"],
                    "confidence": float(verdict.get("confidence", 0)),
                    "reason": str(verdict.get("reason", ""))[:200],
                    "method": f"llm:{label}",
                }
        except Exception as e:
            logger.warning(f"⚠️ [Router] Judge {label} failed: {e}")
    return None


# ── Main entry ────────────────────────────────────────────────────────────────

def route_product(strategy: dict, account_key: str = "account_1") -> dict:
    """
    Decide the destination for one pin.

    Args:
        strategy: CMO strategy dict (title, description, visual_prompt,
                  board_name, niche, tags, ...).
        account_key: "account_1" (HomeDecor) or "account_2" (Tech).

    Returns dict with: product_id, destination_url, product_confidence,
    product_method, product_reason, product_cta. Empty product_id/url means
    "post clean, no destination". Never raises.
    """
    seed = str(strategy.get("title", ""))
    products = get_products()
    try:
        if not ROUTER_ENABLED:
            return _result(products, None, 0.0, "disabled", "PRODUCT_ROUTER_ENABLED=false", seed)

        # Pin → Blog mapping (owner, 1 Nov 2026) — runs BEFORE product
        # scoring and BEFORE the HomeDecor-only scope below, on purpose:
        # a mapped theme's destination is already decided (the blog post,
        # or the prompt pack for garden/scenery themes), and desk/gaming
        # pins live on account_2, which the kit scope would silence.
        _blog = _theme_blog_decision(strategy.get("theme", ""))
        if _blog is not None:
            _theme_raw = str(strategy.get("theme", ""))
            if _blog["kind"] == "prompt_pack":
                _pack_url = _blog["url"]
                if ROUTER_UTM_ENABLED:
                    _sep = "&" if "?" in _pack_url else "?"
                    _pack_url = (
                        _pack_url + _sep
                        + "utm_source=pinterest&utm_medium=pin&utm_campaign=prompt_pack"
                    )
                _pack_cta = PROMPT_PACK_CTAS[
                    int(hashlib.md5(seed.encode("utf-8")).hexdigest(), 16)
                    % len(PROMPT_PACK_CTAS)
                ]
                logger.info(
                    "🧭 [Router] Theme '" + _theme_raw + "' → prompt pack " + _pack_url
                )
                return {
                    "product_id": "prompt_pack",
                    "destination_url": _pack_url,
                    "product_confidence": 1.0,
                    "product_method": "prompt_pack",
                    "product_reason": "theme '" + _theme_raw + "' → prompt pack (theme mapping)",
                    "product_cta": _pack_cta,
                }
            logger.info(
                "🧭 [Router] Theme '" + _theme_raw + "' → blog post " + _blog["url"]
            )
            return {
                "product_id": "blog:" + _blog["slug"],
                "destination_url": _blog["url"],
                "product_confidence": 1.0,
                "product_method": "blog_theme",
                "product_reason": "theme '" + _theme_raw + "' → blog post (blog mapping)",
                "product_cta": "",
            }

        # Trend pin → Blog mapping (owner, 1 Nov 2026) — same idea, other
        # key: a christmas trend pin's destination is already decided (the
        # seasonal post), so it too runs before the HomeDecor-only scope.
        # Unmapped trends (halloween, ...) fall through untouched.
        _trend_blog = _trend_blog_decision(strategy.get("trend", ""))
        if _trend_blog is not None:
            _trend_raw = str(strategy.get("trend", ""))
            logger.info(
                "🧭 [Router] Trend '" + _trend_raw + "' → blog post " + _trend_blog["url"]
            )
            return {
                "product_id": "blog:" + _trend_blog["slug"],
                "destination_url": _trend_blog["url"],
                "product_confidence": 1.0,
                "product_method": "blog_trend",
                "product_reason": "trend '" + _trend_raw + "' → blog post (trend mapping)",
                "product_cta": "",
            }

        if account_key != "account_1":
            return _result(products, None, 1.0, "scope", "Products are HomeDecor-only; tech account routes to none", seed)

        text = _pin_text(strategy)
        scores = {}
        for pid, product in products.items():
            pts, hits = _score_signals(text, product["signals"])
            scores[pid] = {"points": pts, "hits": hits}
        traffic_pts, traffic_hits = _score_signals(text, TRAFFIC_SIGNALS)

        ranked = sorted(scores.items(), key=lambda kv: kv[1]["points"], reverse=True)
        winner, w = ranked[0]
        w_pts = w["points"]
        l_pts = ranked[1][1]["points"] if len(ranked) > 1 else 0
        margin = w_pts - l_pts
        rule_conf = _rule_confidence(w_pts, margin, traffic_pts)

        logger.info(
            "🧭 [Router] "
            + " | ".join(f"{pid}={s['points']} {s['hits'][:4]}" for pid, s in scores.items())
            + f" | traffic={traffic_pts} {traffic_hits[:3]} | rule_conf={rule_conf:.2f}"
        )

        # Clear rule winner — no LLM spend.
        if w_pts >= 3 and rule_conf >= ROUTER_THRESHOLD:
            return _result(
                products, winner, rule_conf, "rules",
                f"signals {w['hits'][:4]} (pts {w_pts} vs {l_pts})",
                seed,
            )

        # Ambiguous — ask the judge, which reads the sheet descriptions.
        if ROUTER_LLM_ENABLED and w_pts >= 1:
            verdict = _llm_judge(strategy, products)
            if verdict:
                if verdict["product"] != "none" and verdict["confidence"] >= ROUTER_THRESHOLD:
                    return _result(
                        products, verdict["product"], verdict["confidence"],
                        verdict["method"], verdict["reason"], seed,
                    )
                return _result(
                    products, None, verdict["confidence"], verdict["method"],
                    f"judge: {verdict['product']} @ {verdict['confidence']:.2f} — {verdict['reason']}",
                    seed,
                )

        # No clear fit — post clean. Designed outcome for scenery/seasonal pins.
        # NOTE: keep this 3.11-safe — no nested f-strings (production runs
        # python:3.11-slim; nested same-quote f-string expressions are a
        # SyntaxError there even though Python 3.12 accepts them).
        score_detail = " / ".join(
            "{} {}".format(pid, s["points"]) for pid, s in scores.items()
        )
        return _result(
            products, None, rule_conf, "rules",
            "no clear fit (" + score_detail + " / traffic " + str(traffic_pts) + ")",
            seed,
        )
    except Exception as e:
        logger.error(f"❌ [Router] route_product failed (pin will post clean): {e}")
        return _result(products, None, 0.0, "error", f"router error: {e}"[:200], seed)


# ── Description CTA step (owner, 7 Dec 2026) ──────────────────────────────────
# Live diagnosis: outbound clicks 13 on 256k impressions. The biggest pins'
# descriptions carried NO CTA at all (the CMO prompt used to BAN CTAs), blog
# pins routed with product_cta="" and only Gumroad kit/pack CTAs were ever
# appended (in agent.py). This deterministic step runs AFTER routing — when
# the final destination is known — and makes the description's FINAL line a
# CTA that matches that destination:
#   blog:<slug>   -> CTA naming that blog list/room, "tap Visit site"
#   prompt pack   -> the pack CTA the router already picked (product_cta)
#   kit / product -> that product's own CTA (product_cta)
#   other URL     -> generic get-the-look CTA
#   NO destination-> soft Save/Follow CTA only (kabhi "visit site/link" nahi)
# Wording rotates (seed = pin title) so consecutive pins never carry the
# identical CTA line. Idempotent: an existing CTA tail is stripped first,
# so running it twice (router node + agent publish path) never doubles.
# Pinterest description cap is 500 chars — the sensory copy is trimmed,
# the CTA never is.

_BLOG_CTA_NOUNS = {
    "bedroom": "bedroom",
    "living-room": "living room",
    "vanity": "vanity corner",
    "desk": "desk setup",
    "christmas-decor-finds": "Christmas decor",
    "new-year-home-reset-essentials": "New Year home reset",
}

_BLOG_CTA_TEMPLATES = [
    "👉 Get this look — every product from this {noun} is listed on our blog (tap Visit site)",
    "👉 Want this {noun} at home? The full product list is on our blog — tap Visit site",
    "Tap Visit site for the complete {noun} list — every piece from this pin, linked on our blog 👉",
]

_GENERIC_LINK_CTAS = [
    "👉 Get this look — tap Visit site for the full list",
    "👉 Want this look at home? Tap Visit site — everything from this pin is linked there",
    "Tap Visit site to shop this look, piece by piece 👉",
]

_SOFT_CTAS = [
    "Save this for your dream-home board 🤍",
    "Save this one for later — your future room will thank you 🤍",
    "Follow along for a new cozy corner every day 🤍",
]

# A trailing paragraph counts as an (old) CTA when it contains one of these
# markers — covers the kit/pack CTAs, the old Christmas blog CTA, blog CTAs
# above, soft CTAs, and any CTA line the CMO's LLM writes itself.
_CTA_MARKERS = (
    "link below", "tap visit site", "tap the link", "visit site",
    "get this look", "save this for your dream", "save this one for later",
    "save this pin", "follow along for", "grab the", "link is below",
    "350 ready-to-use prompts", "this pin began as a single prompt",
    "want to create this image yourself", "love this garden look?",
    "love this look?", "want a garden like this?",
    "this look starts with a plan", "this vibe is a formula",
    "see our christmas products", "full list on our blog",
)


def _is_cta_paragraph(text: str) -> bool:
    low = " " + str(text or "").lower().strip() + " "
    return any(marker in low for marker in _CTA_MARKERS)


def _strip_cta_tail(description: str) -> str:
    """Remove trailing CTA paragraph(s) so a fresh one can be appended once."""
    body = str(description or "").strip()
    while body:
        parts = re.split(r"\n\s*\n|\n", body)
        last = parts[-1].strip()
        if last and _is_cta_paragraph(last):
            body = "\n\n".join(p.strip() for p in parts[:-1]).strip()
            continue
        break
    return body


def _cta_index(seed_text: str, count: int) -> int:
    return int(hashlib.md5(str(seed_text or "").encode("utf-8")).hexdigest(), 16) % count


def choose_cta(destination_url: str = "", product_id: str = "",
               product_cta: str = "", seed_text: str = "") -> str:
    """The ONE CTA line that matches the pin's final destination."""
    if str(product_cta or "").strip():
        return str(product_cta).strip()
    if str(destination_url or "").strip():
        pid = str(product_id or "")
        if pid.startswith("blog:"):
            slug = pid.split(":", 1)[1]
            noun = _BLOG_CTA_NOUNS.get(slug, "room")
            tmpl = _BLOG_CTA_TEMPLATES[_cta_index(seed_text, len(_BLOG_CTA_TEMPLATES))]
            return tmpl.format(noun=noun)
        return _GENERIC_LINK_CTAS[_cta_index(seed_text, len(_GENERIC_LINK_CTAS))]
    return _SOFT_CTAS[_cta_index(seed_text, len(_SOFT_CTAS))]


def apply_description_cta(description: str, destination_url: str = "",
                          product_id: str = "", product_cta: str = "",
                          seed_text: str = "") -> str:
    """
    Return the description with exactly ONE destination-matched CTA as its
    final line, total length <= 500 chars (Pinterest cap). The sensory copy
    is trimmed at a sentence/word boundary when needed; the CTA is kept
    whole. Idempotent.
    """
    cta = choose_cta(destination_url, product_id, product_cta,
                     seed_text or str(description or ""))
    body = _strip_cta_tail(description)
    if not body:
        return cta
    full = body + "\n\n" + cta
    if len(full) <= 500:
        return full
    room = 500 - len(cta) - 2
    cut = body[:room]
    sentence_end = max(cut.rfind(". "), cut.rfind("! "), cut.rfind("? "))
    if sentence_end > room // 2:
        cut = cut[:sentence_end + 1]
    else:
        cut = cut.rsplit(" ", 1)[0].rstrip(",;: ")
    return cut + "\n\n" + cta


def apply_cta_to_strategy(strategy: dict) -> dict:
    """
    Copy of the strategy with its description's CTA normalized against the
    strategy's OWN final routing fields (destination_url / product_id /
    product_cta). Sets product_cta to the applied CTA so logs and the
    publish path agree. Never raises on odd input.
    """
    out = dict(strategy or {})
    try:
        cta = choose_cta(
            out.get("destination_url", ""), out.get("product_id", ""),
            out.get("product_cta", ""), str(out.get("title", "")),
        )
        out["description"] = apply_description_cta(
            out.get("description", ""), out.get("destination_url", ""),
            out.get("product_id", ""), out.get("product_cta", ""),
            str(out.get("title", "")),
        )
        out["product_cta"] = cta
    except Exception as e:  # CTA kabhi pin ko rok nahi sakta
        logger.warning("⚠️ [Router] CTA step failed (pin posts as-is): %s", e)
    return out


# ── Decision logging: Google Sheets (Product_Router_Log tab) ──────────────────

def log_router_decision(strategy: dict, decision: dict, account_key: str = "account_1") -> None:
    """Append one row to the `Product_Router_Log` sheet tab. Never raises."""
    try:
        from sheets.base import _open_worksheet, _throttled_write

        row = [
            datetime.now().isoformat(timespec="seconds"),
            account_key,
            str(strategy.get("title", ""))[:120],
            str(strategy.get("board_name", ""))[:80],
            decision.get("product_id", ""),
            decision.get("destination_url", ""),
            decision.get("product_confidence", 0),
            decision.get("product_method", ""),
            str(decision.get("product_reason", ""))[:200],
        ]
        ws = _open_worksheet(ROUTER_LOG_TAB)
        _throttled_write(lambda: ws.append_row(row))
        logger.info(f"🧭 [Router] Decision logged to Sheets → {decision.get('product_id') or 'none'}")
    except Exception as e:
        logger.warning(f"⚠️ [Router] Sheets decision log failed (non-fatal): {e}")
