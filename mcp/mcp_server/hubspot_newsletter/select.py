"""Pick the listings and articles that go into one newsletter.

Listings come from the MCP catalog: only developments that are active and
already published to the Susi Wix site, with a real CDN image, so every card in
the newsletter links to a page that exists. Articles come from the Wix Blog
inventory that the weekly editorial pipeline publishes.

Nothing here invents content: it normalizes what the pipeline already produced.
"""

from __future__ import annotations

import json
import logging
import re
import sqlite3
from html import unescape
from typing import Any

import requests

from .. import config as mcp_config
from .models import ArticleItem, ListingItem

log = logging.getLogger(__name__)

SITE_URL = mcp_config.WIX_SITE_BASE_URL
BLOG_API_BASE = "https://www.wixapis.com"
POST_PAGE_SIZE = 50
POST_MAX_PAGES = 5

_TAG_RE = re.compile(r"<[^>]+>")
_WS_RE = re.compile(r"\s+")


def _text(value: Any) -> str:
    if not value:
        return ""
    raw = str(value)
    # Source strings are sometimes double-escaped ("&amp;#x27;"), so unwrap
    # until the text is stable before it gets escaped again for the email.
    for _ in range(3):
        unwrapped = unescape(raw)
        if unwrapped == raw:
            break
        raw = unwrapped
    text = _WS_RE.sub(" ", _TAG_RE.sub(" ", raw)).strip()
    # Wix media display names carry the file extension; keep it out of alt text.
    return re.sub(r"\.(?:webp|jpe?g|png|gif|avif)$", "", text, flags=re.IGNORECASE)


def clip_sentences(text: str, limit: int = 240) -> str:
    """Trim to whole sentences so a card never ends mid-word."""
    text = (text or "").strip()
    if len(text) <= limit:
        return text
    out: list[str] = []
    for sentence in re.split(r"(?<=[.!?])\s+", text):
        if out and len(" ".join(out + [sentence])) > limit:
            break
        out.append(sentence)
    return (" ".join(out) or text)[:limit].rstrip(" ,;:")


def public_description(intro_html: str | None, *, title: str, limit: int = 240) -> str:
    """First usable sentences of the copy already published on the Wix page.

    The page copy starts with its own heading, which is not part of the
    description, so headings are dropped before the text is flattened. Never
    uses ``developments.summary``: that column carries operator notes and price
    provenance, which must not reach a subscriber.
    """
    if not intro_html:
        return ""
    without_headings = re.sub(r"<h[1-6][^>]*>.*?</h[1-6]>", " ", str(intro_html),
                              flags=re.S | re.I)
    text = _text(without_headings)
    if not text:
        return ""
    head = _WS_RE.sub(" ", title).strip().lower()
    if text.lower().startswith(head):
        text = text[len(head):].strip(" .:-—")
    sentences = re.split(r"(?<=[.!?])\s+", text)
    out: list[str] = []
    for sentence in sentences:
        if not sentence:
            continue
        if out and len(" ".join(out + [sentence])) > limit:
            break
        out.append(sentence)
    return " ".join(out)[:limit].strip()


def listing_path(name: str, location: str | None, *, rental: bool = False) -> str:
    """Mirror the URL shape the Wix writer produces.

    Kept in step with ``mcp_server.wix_service`` (which owns the canonical
    path) and ``reaiupdate.webflow.wix_update.generate_slugs``.
    """
    from urllib.parse import quote
    raw = f"{name} - {location}" if location else name
    slug = raw.lower().replace(" - ", "---").replace(" ", "-")
    slug = re.sub(r"[^a-z0-9-]", "", slug)
    if rental:
        slug = f"{slug}-rental"
    return f"/real-estate-listings/{quote(slug, safe='-')}"


def _connect(db_path) -> sqlite3.Connection:
    conn = sqlite3.connect(str(db_path))
    conn.row_factory = sqlite3.Row
    return conn


def _format_price(currency: str | None, total: float | None) -> str:
    if not total:
        return ""
    symbol = {"USD": "US$", "MXN": "MX$"}.get((currency or "USD").upper(), (currency or "").upper())
    return f"From {symbol}{total:,.0f}"


def listing_candidates(limit: int = 12, *, db_path=None) -> list[ListingItem]:
    """Active, Wix-published listings that have a public image, newest first."""
    conn = _connect(db_path or mcp_config.CATALOG_DB)
    try:
        rows = conn.execute(
            """
            WITH media AS (
                SELECT dev_slug, file_json,
                       ROW_NUMBER() OVER (PARTITION BY dev_slug ORDER BY created_at) AS rn
                FROM wix_media_cache
            ),
            prices AS (
                SELECT dev_slug, currency, MIN(price_total) AS total
                FROM price_observations
                WHERE price_total IS NOT NULL AND price_total > 0
                GROUP BY dev_slug
            ),
            content AS (
                SELECT dev_slug, content_json FROM wix_content_cache
            )
            SELECT d.slug, d.name, d.location, d.zone, d.property_type, d.status,
                   d.summary, d.price_range, d.delivery_status, d.unit_configs,
                   m.file_json, p.currency, p.total, c.content_json
            FROM developments d
            JOIN wix_links w ON w.dev_slug = d.slug
                 AND w.link_state IN ('linked', 'verified')
                 AND w.last_sync_status = 'succeeded'
            JOIN media m ON m.dev_slug = d.slug AND m.rn = 1
            LEFT JOIN prices p ON p.dev_slug = d.slug
            LEFT JOIN content c ON c.dev_slug = d.slug
            WHERE d.lifecycle_state = 'active'
            ORDER BY d.updated_at DESC
            LIMIT ?
            """,
            (limit,),
        ).fetchall()
    finally:
        conn.close()

    items: list[ListingItem] = []
    for row in rows:
        try:
            file_json = json.loads(row["file_json"] or "{}")
        except ValueError:
            continue
        image_url = (file_json.get("url") or "").strip()
        if not image_url.startswith("https://"):
            continue
        alt = _text(file_json.get("displayName")) or f"{row['name']} {row['location'] or ''}".strip()
        content = {}
        try:
            content = json.loads(row["content_json"] or "{}")
        except ValueError:
            pass
        title = f"{row['name']} — {row['location']}" if row["location"] else row["name"]
        # Public copy from the listing's own Wix page, then the SEO description.
        # developments.summary is deliberately never used: it holds operator
        # notes and price provenance that must not reach subscribers.
        description = (public_description(content.get("intro_html"), title=title)
                       or public_description(content.get("meta_description"), title=title))
        if not description:
            facts = [row["property_type"], row["zone"] or row["location"]]
            description = " · ".join(f for f in facts if f)
        price = _text(row["price_range"]) or _format_price(row["currency"], row["total"])
        rental = "rental" in (row["status"] or "").lower()
        items.append(ListingItem(
            id=row["slug"],
            title=title,
            description=description,
            price=price,
            location=_text(row["zone"]) or _text(row["location"]),
            property_type=_text(row["property_type"]),
            units=_text(row["unit_configs"]),
            image_url=image_url,
            image_alt=alt,
            url=SITE_URL + listing_path(row["name"], row["location"], rental=rental),
        ))
    return items


def _blog_headers() -> dict[str, str] | None:
    # The newsletter links articles a reader can open, so it reads the project
    # the live site serves, not the legacy Editor one.
    key, site_id = mcp_config.WIX_API_KEY, mcp_config.WIX_BLOG_SITE_ID
    if not key or not site_id:
        log.warning("Wix Blog credentials missing; no articles can be selected")
        return None
    return {"Authorization": key, "wix-site-id": site_id, "Content-Type": "application/json"}

def _post_url(post: dict) -> str:
    """The URL a reader can actually open.

    Wix's stored `url.path` is not that: on the Headless project an *English*
    post carries `/es/post/<slug>`, because the path was written when the post
    was created and the project's locale handling never rewrote it. The live
    site builds the address from the post's own `language` and `slug` (see
    `PostView.astro`), so English posts live at `/post/<slug>`. Trusting
    `url.path` put four `/es/` links into a newsletter sent to English readers,
    and every one of them was a 404.
    """
    slug = str(post.get("slug") or "").strip()
    language = str(post.get("language") or "en").strip().lower()
    if slug:
        prefix = "/es" if language.startswith("es") else ""
        return f"{SITE_URL}{prefix}/post/{slug}"
    value = post.get("url") or {}
    if isinstance(value, dict):
        base = str(value.get("base") or SITE_URL).strip().rstrip("/")
        if not base.startswith(("http://", "https://")):
            base = "https://" + base
        path = str(value.get("path") or "").strip().lstrip("/")
        return base + ("/" + path if path else "")
    return str(value or "")


def article_candidates(limit: int = 9, *, session: requests.Session | None = None,
                       timeout: float = 40.0,
                       max_age_days: int | None = 180) -> list[ArticleItem]:
    """Published Wix Blog posts, newest first, with a cover image and URL."""
    headers = _blog_headers()
    if not headers:
        return []
    session = session or requests.Session()
    posts: list[dict] = []
    cursor = None
    for _ in range(POST_MAX_PAGES):
        paging: dict[str, Any] = {"limit": POST_PAGE_SIZE}
        if cursor:
            paging["cursor"] = cursor
        response = session.post(
            f"{BLOG_API_BASE}/v3/posts/query", headers=headers, timeout=timeout,
            json={"query": {"cursorPaging": paging,
                            "sort": [{"fieldName": "firstPublishedDate", "order": "DESC"}]},
                  "fieldsets": ["SEO", "URL"]},
        )
        if response.status_code >= 400:
            log.warning("Wix Blog query returned HTTP %s", response.status_code)
            break
        payload = response.json()
        posts.extend(p for p in payload.get("posts") or [] if isinstance(p, dict))
        meta = payload.get("pagingMetadata") or {}
        cursor = (meta.get("cursors") or {}).get("next")
        if not meta.get("hasNext") or not cursor or len(posts) >= limit * 4:
            break

    if max_age_days:
        posts = _filter_recent(posts, max_age_days)
    # The newsletter is English. Wix keeps a Spanish twin of every story; using
    # both would duplicate the story and mix languages. The post's own
    # ``language`` field is authoritative (URL prefixes are not reliable).
    english = [p for p in posts if str(p.get("language") or "en").lower().startswith("en")]
    posts = english

    items: list[ArticleItem] = []
    for post in posts:
        url = _post_url(post)
        cover = ((post.get("media") or {}).get("wixMedia") or {}).get("image") or {}
        image_url = (cover.get("url") or "").strip()
        if not url.startswith("https://") or not image_url.startswith("https://"):
            continue
        seo = post.get("seoData") or {}
        items.append(ArticleItem(
            id=str(post.get("id") or ""),
            title=_text(post.get("title")),
            summary=clip_sentences(
                _text(seo.get("description")) or _text(post.get("excerpt") or "")),
            image_url=image_url,
            image_alt=_text(cover.get("altText")) or _text(post.get("title")),
            url=url,
        ))
    # The blog is bilingual: each story exists twice, with a translated slug
    # and the same cover image. Keep one card per story, preferring the
    # English URL, or the newsletter shows twins.
    return _dedupe_stories(items)[:limit]


def _filter_recent(posts: list[dict], max_age_days: int) -> list[dict]:
    """Drop stale posts, but never empty the pool: a quiet blog still gets a card."""
    from datetime import datetime, timedelta, timezone
    cutoff = datetime.now(timezone.utc) - timedelta(days=max_age_days)
    fresh = []
    for post in posts:
        stamp = post.get("firstPublishedDate") or post.get("lastPublishedDate")
        try:
            when = datetime.fromisoformat(str(stamp).replace("Z", "+00:00"))
        except (TypeError, ValueError):
            continue
        if when.tzinfo and cutoff <= when <= datetime.now(timezone.utc):
            fresh.append(post)
    return fresh


def _story_key(item: ArticleItem) -> str:
    from urllib.parse import urlparse
    image = urlparse(item.image_url)
    return (image.netloc + image.path).lower()


def _dedupe_stories(items: list[ArticleItem]) -> list[ArticleItem]:
    kept: dict[str, ArticleItem] = {}
    for item in items:
        key = _story_key(item)
        current = kept.get(key)
        if current is None:
            kept[key] = item
        elif "/es/" in current.url and "/es/" not in item.url:
            kept[key] = item
    return list(kept.values())


def article_text(post_id: str, *, session: requests.Session | None = None,
                 limit: int = 6000) -> str:
    """Full published text of one article, for writing an accurate standfirst."""
    headers = _blog_headers()
    if not headers or not post_id:
        return ""
    session = session or requests.Session()
    try:
        response = session.get(f"{BLOG_API_BASE}/v3/posts/{post_id}", headers=headers,
                               params=[("fieldsets", "CONTENT_TEXT")], timeout=40)
        if response.status_code >= 400:
            return ""
        return str((response.json().get("post") or {}).get("contentText") or "")[:limit]
    except requests.RequestException:
        return ""


def pick(candidates: list, slots: int, recently_used: set[str]) -> tuple[list, list[str]]:
    """Choose ``slots`` items, preferring ones not used in recent issues.

    Never fills empty slots with previously used material.
    """
    warnings: list[str] = []
    fresh = [c for c in candidates if c.id not in recently_used]
    chosen = fresh[:slots]
    return chosen, warnings
