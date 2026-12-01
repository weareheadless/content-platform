#!/usr/bin/env python3
"""Build this week's Susi editorial brief from the REAI city research.

The research decides what is worth writing about; editorial decides whether it
is worth publishing, how it is written, and whether every quote survives. This
script only translates this week's packets into a brief: one question, one
angle, and the public pages that answer it.

Deterministic on purpose. A subject picked by a model before the writer has
read anything is another opinion to debug; the packets already rank what is new,
and the story that mentions supply, prices, permits or construction newest wins.
"""

from __future__ import annotations

import argparse
import json
import os
import re
from datetime import datetime, timedelta, timezone
from pathlib import Path

REQUIRED_CITIES = (
    "Akumal", "Bacalar", "Cozumel", "Puerto Aventuras",
    "Puerto Morelos", "Tulum", "Playa del Carmen", "Cancún",
)
KEYWORDS = (
    "oversupply", "sobreoferta", "price", "precio", "permit", "permiso",
    "approval", "autoriza", "construction", "construcción", "inventory",
    "inventario", "sales", "ventas", "supply", "oferta", "rental", "renta",
)
LISTING_PATHS = ("/tag/", "/category/", "/categoria/", "/autor/", "/author/", "/archivos")
# Portals publish a standing market-analysis page per city; it is never the
# week's story and it always outranks real reporting on recency alone.
PORTAL_HOSTS = ("casamigo.net", "mayaocean.com")
PORTAL_TITLES = ("market analysis", "análisis de mercado", "real estate in ")


def _city_key(city: str) -> str:
    return re.sub(r"[^a-z0-9]+", "-", city.casefold()).strip("-")


def _parse_date(value: object) -> datetime | None:
    text = str(value or "").strip()
    if not text:
        return None
    try:
        parsed = datetime.fromisoformat(text.replace("Z", "+00:00"))
    except ValueError:
        return None
    return parsed if parsed.tzinfo else parsed.replace(tzinfo=timezone.utc)


def _usable_url(value: object) -> bool:
    url = str(value or "").strip()
    if not url.startswith("https://"):
        return False
    lowered = url.casefold()
    if any(marker in lowered for marker in LISTING_PATHS):
        return False
    return not any(host in lowered for host in PORTAL_HOSTS)


def _stories(data_dir: Path, now: datetime) -> list[dict]:
    cutoff = now - timedelta(days=28)
    stories: list[dict] = []
    for city in REQUIRED_CITIES:
        packet = data_dir / f"{_city_key(city)}_city_research.json"
        if not packet.is_file():
            continue
        try:
            payload = json.loads(packet.read_text(encoding="utf-8"))
        except (OSError, json.JSONDecodeError):
            continue
        news = payload.get("news") or payload.get("sources") or []
        for item in news:
            if not isinstance(item, dict):
                continue
            url = item.get("public_url") or item.get("url")
            if not _usable_url(url):
                continue
            published = _parse_date(item.get("published_at"))
            if published is not None and published < cutoff:
                continue
            title = str(item.get("title") or "").strip()
            summary = str(item.get("investor_summary") or item.get("relevance_note")
                          or item.get("excerpt") or "").strip()
            if not title or any(marker in title.casefold() for marker in PORTAL_TITLES):
                continue
            text = f"{title} {summary}".casefold()
            score = sum(2 for word in KEYWORDS if word in text)
            score += 3 if published and (now - published).days <= 7 else 0
            stories.append({
                "city": city, "title": title, "summary": summary, "url": url,
                "published_at": published.isoformat() if published else "",
                "score": score,
            })
    stories.sort(key=lambda row: (row["score"], row["published_at"]), reverse=True)
    return stories


def build_brief(data_dir: Path, *, now: datetime, site_id: str = "",
                min_sources: int = 3, max_sources: int = 12,
                period: str = "") -> dict:
    stories = _stories(data_dir, now)
    if not stories:
        raise SystemExit("no usable city research news for this week's brief")
    lead = stories[0]
    city = lead["city"]
    headline = lead["title"].rstrip(".")
    if len(headline) > 110:
        headline = headline[:110].rsplit(" ", 1)[0].rstrip(" ,;:-") + "…"
    question = (
        f"{headline} — what does it mean for buyers and investors "
        f"in {city} and the wider Riviera Maya?"
    )
    angle = (
        f"Use this week's reported evidence for {city} and the other Riviera Maya "
        "markets to separate what the reporting establishes from what buyers still "
        "have to verify at the property level. Do not assert a price effect the "
        "sources do not measure."
    )
    urls: list[str] = []
    for story in stories:
        if story["url"] not in urls:
            urls.append(story["url"])
        if len(urls) >= max_sources:
            break
    key = period or now.strftime("%G-W%V")
    return {
        "tenant": "susimacdonald",
        "destination": {
            "adapter": "wix_blog",
            "site_id": site_id,
            "domain": "www.susimacdonald.com",
        },
        "mode": "brief",
        "format": "article",
        "locales": ["en", "es"],
        "topic": {
            "question": question[:500],
            "angle": angle,
            "primary_keyword": "Riviera Maya real estate market",
            "cluster": f"{city} market",
        },
        "evidence": {"source_urls": urls, "min_sources": min_sources},
        "voice": "susi",
        "target": {"mode": "auto"},
        "policy": {
            "approval": "none",
            "publish": True,
            "min_words": 700,
            "max_words": 1600,
            "fact_check_rounds": 2,
            "on_unverified": "hold",
            "deadline_seconds": 1200,
        },
        "idempotency_key": f"susi-{key}-editorial",
        "metadata": {"lead_city": city, "lead_title": lead["title"]},
    }


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--data-dir", type=Path, default=Path("/REAIupdate/data"))
    parser.add_argument("--output", type=Path, required=True)
    # The Headless project owns the pages and the blog the live site serves.
    # Defaulting to WIX_SITE_ID pointed the weekly article at the legacy Editor
    # project, where it was written and published but never read by anyone.
    parser.add_argument(
        "--site-id",
        default=os.getenv("WIX_CMS_SITE_ID") or os.getenv("WIX_SITE_ID", ""),
    )
    parser.add_argument("--period", default="")
    args = parser.parse_args(argv)
    brief = build_brief(args.data_dir, now=datetime.now(timezone.utc),
                        site_id=args.site_id, period=args.period)
    args.output.parent.mkdir(parents=True, exist_ok=True)
    args.output.write_text(json.dumps(brief, ensure_ascii=False, indent=2) + "\n",
                           encoding="utf-8")
    print(json.dumps({"brief": str(args.output), "question": brief["topic"]["question"],
                      "sources": len(brief["evidence"]["source_urls"])}))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
