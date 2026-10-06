"""Shared helpers for CasaMigo's editorial surfaces.

The Blog Posts collection predates the City Brief reading layer and stores most
of its visual structure as inline Rich Text styles. These helpers add stable,
semantic classes without rewriting the article's prose. Live Pulse documents
are now linked from the Weekly Market Briefs section itself, so this module no
longer injects a duplicate market-context panel into published HTML.
"""

from __future__ import annotations

from datetime import datetime, timezone
import re
from typing import Any, Iterable
import unicodedata
from urllib.parse import urlparse, urlunparse

from bs4 import BeautifulSoup, Tag


PUBLIC_SITE_ORIGIN = "https://www.casamigo.net"
PUBLIC_DOCUMENT_HOSTS = {
    "www.casamigo.net",
    "casamigo.net",
    "static.casamigo.net",
    "drive.google.com",
    "docs.google.com",
}
RETIRED_EDITORIAL_PREFIXES = ("/property-news/", "/post/")


def _classes(tag: Tag) -> list[str]:
    classes = tag.get("class", [])
    if isinstance(classes, str):
        classes = classes.split()
    return list(classes)


def _add_class(tag: Tag, class_name: str) -> None:
    classes = _classes(tag)
    if class_name not in classes:
        classes.append(class_name)
    tag["class"] = classes


def _style_contains(tag: Tag, value: str) -> bool:
    return value.lower() in (tag.get("style", "") or "").lower()


def _direct_tags(soup: BeautifulSoup) -> list[Tag]:
    return [child for child in soup.contents if isinstance(child, Tag)]


def decorate_article_html(html_body: str) -> str:
    """Attach stable classes to the existing generated article structure.

    The generated reports already contain reliable anchors (thesis IDs, the
    market-briefs ID, and inline style signatures).  Decorating those nodes is
    deliberately non-destructive: the original inline values remain available
    for rollback, while the blog stylesheet can target a maintainable class
    contract for both existing and future posts.
    """

    soup = BeautifulSoup(html_body or "", "html.parser")
    direct = _direct_tags(soup)
    if not direct:
        return str(soup)

    summary = direct[0]
    if summary.name == "div":
        _add_class(summary, "casa-blog-summary")

    layout = next(
        (
            tag
            for tag in direct[1:]
            if tag.name == "div"
            and _style_contains(tag, "display: flex")
            and _style_contains(tag, "gap: 48px")
        ),
        None,
    )
    if layout is not None:
        _add_class(layout, "casa-blog-layout")
        columns = [child for child in layout.find_all("div", recursive=False)]
        if columns:
            _add_class(columns[0], "casa-blog-main")
        if len(columns) > 1:
            _add_class(columns[-1], "casa-blog-rail")

    for heading in soup.find_all("h2"):
        heading_id = (heading.get("id") or "").lower()
        if heading_id in {"thesis-1", "thesis-2", "market-briefs"}:
            _add_class(heading, "casa-blog-section-heading")
        if heading_id == "market-briefs":
            sibling = heading.find_next_sibling()
            if isinstance(sibling, Tag):
                _add_class(sibling, "casa-blog-market-briefs")

    for tag in soup.find_all("div"):
        if _style_contains(tag, "background-color: #fff6f0"):
            _add_class(tag, "casa-blog-translation")
        if _style_contains(tag, "box-shadow: 0 4px 12px"):
            _add_class(tag, "casa-blog-acquisition-card")
            image = tag.find("img")
            if isinstance(image, Tag):
                _add_class(image, "casa-blog-acquisition-image")

    return str(soup)


def _iso_timestamp(value: Any) -> str:
    if isinstance(value, datetime):
        dt = value
    else:
        text = str(value or "").strip()
        if not text:
            return ""
        try:
            dt = datetime.fromisoformat(text.replace("Z", "+00:00"))
        except ValueError:
            return text
    if dt.tzinfo is None:
        dt = dt.replace(tzinfo=timezone.utc)
    return dt.astimezone(timezone.utc).isoformat().replace("+00:00", "Z")


def _public_candidate(raw_candidate: Any) -> str:
    """Normalize one candidate without inventing a destination."""

    candidate = str(raw_candidate or "").strip()
    if not candidate or candidate in {"#", "/"}:
        return ""
    if candidate.startswith("/"):
        candidate = f"{PUBLIC_SITE_ORIGIN}{candidate}"
    parsed = urlparse(candidate)
    if (
        parsed.scheme not in {"http", "https"}
        or parsed.netloc not in PUBLIC_DOCUMENT_HOSTS
        or any(parsed.path.startswith(prefix) for prefix in RETIRED_EDITORIAL_PREFIXES)
    ):
        return ""
    if parsed.netloc in {"www.casamigo.net", "casamigo.net"} and (
        parsed.path.rstrip("/") == "/properties"
        or parsed.path.startswith("/properties/")
    ):
        return ""
    return candidate


def _normalised_label(value: Any) -> str:
    text = unicodedata.normalize("NFKD", str(value or ""))
    text = "".join(char for char in text if not unicodedata.combining(char))
    return re.sub(r"[^a-z0-9]+", " ", text.casefold()).strip()


def _is_listing_url(value: str) -> bool:
    """Return true only for an individual CasaMigo property route."""

    if not value:
        return False
    parsed = urlparse(value)
    return (
        parsed.netloc in {"www.casamigo.net", "casamigo.net"}
        and bool(re.match(r"^/property/[^/]+/?$", parsed.path))
    )


def public_source_url(item: dict[str, Any]) -> str:
    """Return a live source or individual listing URL for a source payload.

    Qdrant records are not completely uniform: newer records have a ``slug``
    and older records may only have ``property_url``.  The retired
    ``/property-news/`` and ``/post/`` routes must never be emitted.  If no
    direct source exists, the item's individual listing is the only safe
    fallback; the generic ``/properties`` index is deliberately not used.
    """

    candidates = [
        item.get("document_url"),
        item.get("pdf_url"),
        item.get("source_url"),
        item.get("url"),
        item.get("listing_url"),
        item.get("property_url"),
    ]

    for raw_candidate in candidates:
        candidate = _public_candidate(raw_candidate)
        if candidate:
            return candidate
    return ""


def public_listing_url(item: dict[str, Any]) -> str:
    """Return an individual CasaMigo listing URL, never a listings index."""

    for raw_candidate in (item.get("listing_url"), item.get("property_url")):
        candidate = _public_candidate(raw_candidate)
        if _is_listing_url(candidate):
            return candidate
    return ""


def _public_url(item: dict[str, Any]) -> str:
    """Backward-compatible private alias for older callers."""

    return public_source_url(item)


def _localized_public_url(url: str, locale: str) -> str:
    """Prefix a public CasaMigo path for the Spanish article fallback."""

    if locale != "es" or not url:
        return url
    parsed = urlparse(url)
    if parsed.netloc not in {"www.casamigo.net", "casamigo.net"}:
        return url
    if parsed.path == "/es" or parsed.path.startswith("/es/"):
        return url
    return urlunparse(
        (
            parsed.scheme,
            parsed.netloc,
            f"/es{parsed.path or ''}",
            parsed.params,
            parsed.query,
            parsed.fragment,
        )
    )


def build_live_snapshot(
    items: Iterable[dict[str, Any]] | None,
    *,
    generated_at: datetime | None = None,
    window_days: int = 7,
    limit: int = 8,
    listing_index: dict[str, str] | None = None,
) -> dict[str, Any]:
    """Build a public-safe snapshot from the verified Pulse payloads."""

    normalized: list[dict[str, Any]] = []
    seen: set[tuple[str, str]] = set()
    for item in items or []:
        title = str(item.get("short_title") or item.get("title") or "").strip()
        if not title:
            continue
        source_url = public_source_url(item)
        listing_url = public_listing_url(item)
        url = source_url or listing_url
        key = (title.casefold(), url)
        if key in seen:
            continue
        seen.add(key)
        normalized.append(
            {
                "title": title,
                "development_name": str(
                    item.get("development_name") or item.get("development") or ""
                ).strip(),
                "city": str(item.get("city") or "Riviera Maya").strip(),
                "category": str(item.get("category") or "Market update").strip(),
                "summary": str(
                    item.get("twitter_summary") or item.get("summary_text") or ""
                ).strip(),
                "timestamp": _iso_timestamp(item.get("timestamp")),
                "url": url,
                "source_url": source_url,
                "listing_url": listing_url,
            }
        )

    normalized.sort(key=lambda row: row.get("timestamp", ""), reverse=True)
    normalized = normalized[: max(1, min(int(limit), 12))]
    source_cutoff = next(
        (row["timestamp"] for row in normalized if row.get("timestamp")), ""
    )
    now = generated_at or datetime.now(timezone.utc)
    return {
        "schema_version": "1",
        "generated_at": _iso_timestamp(now),
        "source": "Qdrant development_events / public Pulse updates",
        "window_days": int(window_days),
        "source_cutoff": source_cutoff,
        "item_count": len(normalized),
        "items": normalized,
        "listing_index": {
            _normalised_label(name): url
            for name, url in (listing_index or {}).items()
            if _normalised_label(name) and _is_listing_url(url)
        },
    }


def normalize_market_brief_links(
    html_body: str,
    items: Iterable[dict[str, Any]] | None = None,
    listing_index: dict[str, str] | None = None,
) -> str:
    """Make every Weekly Market Brief anchor resolve to its own listing.

    The LLM is given the correct URL, but this deterministic pass protects the
    published HTML from stale prompts, copied retired links, and generic index
    fallbacks.  An unresolved item is left visibly unlinked rather than sent to
    an unrelated property or to ``/properties``.  The optional catalog index
    covers older brief rows outside the live seven-day event window.
    """

    soup = BeautifulSoup(html_body or "", "html.parser")
    rows: list[dict[str, str]] = []
    for item in items or []:
        listing_url = public_listing_url(item)
        if not listing_url:
            continue
        rows.append(
            {
                "development_name": str(
                    item.get("development_name") or item.get("development") or ""
                ).strip(),
                "title": str(item.get("short_title") or item.get("title") or "").strip(),
                "city": str(item.get("city") or "").strip(),
                "listing_url": listing_url,
            }
        )

    catalog_index = {
        _normalised_label(name): url
        for name, url in (listing_index or {}).items()
        if _normalised_label(name) and _is_listing_url(url)
    }

    market_block = soup.select_one("#market-briefs + div, .casa-blog-market-briefs")
    if not market_block:
        return str(soup)

    def find_listing(link: Tag) -> str:
        label = _normalised_label(link.get_text(" ", strip=True))
        row_label = _normalised_label(link.find_parent("li").get_text(" ", strip=True)) if link.find_parent("li") else ""
        for row in rows:
            development = _normalised_label(row["development_name"])
            title = _normalised_label(row["title"])
            city = _normalised_label(row["city"])
            if development and (label == development or development in row_label):
                if not city or city in row_label:
                    return row["listing_url"]
            if title and (label == title or title in row_label):
                return row["listing_url"]
        catalog_matches = [
            (len(name), url)
            for name, url in catalog_index.items()
            if name and (label == name or name in row_label)
        ]
        return max(catalog_matches, default=(0, ""))[1]

    for link in market_block.select("a"):
        href = str(link.get("href") or "").strip()
        target = find_listing(link)
        if target:
            link["href"] = target
            link["data-casamigo-listing-link"] = "true"
            link.attrs.pop("data-casamigo-unresolved", None)
            link["title"] = "View the individual CasaMigo listing"
        elif not _is_listing_url(_public_candidate(href)):
            link.attrs.pop("href", None)
            link["data-casamigo-unresolved"] = "listing"
            link.attrs.pop("title", None)

    return str(soup)


def remove_live_context(html_body: str) -> str:
    """Remove legacy duplicate Pulse panels from existing published HTML."""

    soup = BeautifulSoup(html_body or "", "html.parser")
    for panel in soup.select("[data-blog-live-panel], .casa-blog-live-panel"):
        panel.decompose()
    return str(soup)


def inject_live_context(
    html_body: str,
    items: Iterable[dict[str, Any]] | None = None,
    *,
    locale: str = "en",
) -> str:
    """Backward-compatible no-op that strips the retired duplicate panel.

    Older callers used this function to inject a live panel. Keeping the
    callable avoids breaking external scripts while ensuring new posts follow
    the single-source-of-truth design: links live in Weekly Market Briefs.
    """

    del items, locale
    return remove_live_context(html_body)
