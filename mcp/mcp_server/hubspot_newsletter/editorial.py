"""One editorial pass: read everything, find a theme, write the issue.

The model receives a dossier — every candidate article with its real text, every
candidate listing with its real facts, and the week's research as background —
and decides what this issue is about, which items support it, and how they
connect. Nothing here picks items by rule, forces a city match, or pads slots.

The only code-side constraints are structural: the IDs it returns must be real,
the JSON must parse, and the text fields must be non-empty so the renderer has
something to place.
"""

from __future__ import annotations

import json
import logging
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any

from . import select
from .exceptions import NewsletterCopyError
from .models import ArticleItem, ListingItem

log = logging.getLogger(__name__)

ARTICLE_TEXT_CHARS = 5000
# One link out per issue: the letter is the argument, the article is depth.
MAX_ARTICLE_LINKS = 1
LISTING_FACTS_CHARS = 1200


@dataclass
class Edition:
    theme: str
    listings: list[ListingItem]
    articles: list[ArticleItem]
    copy: dict[str, Any] = field(default_factory=dict)

    @property
    def body(self) -> str:
        return str(self.copy.get("body") or "")

    @property
    def listing_notes(self) -> dict[str, str]:
        return self.copy.get("listing_notes") or {}


def research_context() -> dict:
    """Dated, source-registered regional reporting, used as background only.

    Reuses the weekly blog writer's freshness, citation and publisher gates, so
    the newsletter and the articles work from the same evidence.
    """
    try:
        from reaiupdate.wix_blog.editorial import build_weekly_evidence
    except ImportError:
        log.warning("research adapter unavailable (needs PYTHONPATH with the repo root)")
        return {"market": [], "recent_news": []}
    try:
        evidence = build_weekly_evidence(Path("/REAIupdate/data"))
    except Exception as exc:  # noqa: BLE001 - research is optional context
        log.warning("research adapter failed: %s", exc)
        return {"market": [], "recent_news": []}
    # Market conditions matter as much as the news: an advisor needs to know
    # what a market is short of and what it is drowning in before deciding what
    # is worth showing. Pass the city research through, trimmed to what a
    # monthly letter can actually use.
    cities = []
    for row in evidence.get("cities", []):
        context = row.get("context") or {}
        cities.append({
            "city": row.get("city"),
            **{key: context.get(key) for key in
               ("market_thesis", "market_state", "investment_position",
                "headwinds", "tailwinds", "regulatory_outlook")
               if context.get(key)},
        })
    news = [{"title": r.get("title"), "summary": (r.get("summary") or "")[:600],
             "publisher": r.get("publisher"), "published_at": r.get("published_at"),
             "cities": r.get("cities")}
            for r in evidence.get("recent_news", [])[:15]]
    return {"market": cities, "recent_news": news}


def build_dossier(listings: list[ListingItem], articles: list[ArticleItem],
                  research: dict) -> dict:
    article_rows = []
    for index, item in enumerate(articles, 1):
        text = select.article_text(item.id) or item.summary
        article_rows.append({
            "ref": f"A{index}",
            "title": item.title,
            "published": getattr(item, "published_at", "") or "",
            "url": item.url,
            "text": text[:ARTICLE_TEXT_CHARS],
        })
    listing_rows = [
        {"ref": f"L{index}", "title": item.title, "location": item.location,
         "type": item.property_type, "units": item.units[:200],
         "price": item.price, "facts": item.description[:LISTING_FACTS_CHARS],
         "url": item.url}
        for index, item in enumerate(listings, 1)
    ]
    return {
        "articles": article_rows,
        "listings": listing_rows,
        # What she actually represents right now, by city and type: without this
        # the model cannot see that the pool is mostly small condos, or that a
        # villa is the only one of its kind on the books.
        "inventory": _inventory_shape(listings),
        **research,
    }


def _inventory_shape(listings: list[ListingItem]) -> list[dict]:
    counts: dict[tuple[str, str], int] = {}
    for item in listings:
        city = item.title.split(" — ")[-1].strip() if " — " in item.title else item.location
        key = (city or "unknown", item.property_type or "unknown")
        counts[key] = counts.get(key, 0) + 1
    return [{"city": city, "type": kind, "count": count}
            for (city, kind), count in sorted(counts.items())]


def compose(writer, listings: list[ListingItem], articles: list[ArticleItem],
            research: dict) -> Edition:
    dossier = build_dossier(listings, articles, research)
    payload = writer.compose(dossier)

    article_lookup = {f"A{i}": item for i, item in enumerate(articles, 1)}
    listing_lookup = {f"L{i}": item for i, item in enumerate(listings, 1)}

    def pick(key: str, lookup: dict) -> list[tuple[str, Any]]:
        refs = payload.get(key) or []
        if not isinstance(refs, list):
            raise NewsletterCopyError(f"{key} must be a list")
        unknown = [r for r in refs if r not in lookup]
        if unknown:
            raise NewsletterCopyError(f"{key} references items outside the dossier: {unknown}")
        return [(ref, lookup[ref]) for ref in dict.fromkeys(refs)]

    chosen_articles = pick("article_refs", article_lookup)
    if len(chosen_articles) > MAX_ARTICLE_LINKS:
        log.warning("model referenced %d articles; keeping the first %d",
                    len(chosen_articles), MAX_ARTICLE_LINKS)
        chosen_articles = chosen_articles[:MAX_ARTICLE_LINKS]
    chosen_listings = pick("listing_refs", listing_lookup)
    # Re-key the model's notes by item id so callers never deal with refs.
    notes = payload.get("listing_notes") or {}
    payload["listing_notes"] = {item.id: str(notes.get(ref) or "").strip()
                                for ref, item in chosen_listings
                                if str(notes.get(ref) or "").strip()}
    # An issue written from the market research alone is legitimate; an article
    # is only used if it supports the argument.
    theme = str(payload.get("theme") or "").strip()
    if not theme:
        raise NewsletterCopyError("the model returned no theme")

    log.info("theme: %s | articles: %s | listings: %s", theme,
             [i.id[:8] for _, i in chosen_articles], [i.id for _, i in chosen_listings])
    return Edition(theme=theme,
                   listings=[item for _, item in chosen_listings],
                   articles=[item for _, item in chosen_articles],
                   copy=payload)
