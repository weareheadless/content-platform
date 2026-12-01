#!/usr/bin/env python3
"""Build this week's Susi editorial brief from the REAI city research.

The research decides what is worth writing about; editorial decides whether it
is worth publishing, how it is written, and whether every quote survives. This
script only translates this week's packets into a brief: one question, one
angle, and the public pages that answer it.

Deterministic on purpose. A subject picked by a model before the writer has
read anything is another opinion to debug; the packets already rank what is new,
and the story that mentions supply, prices, permits or construction newest wins.

**The angle is the brief.** An article is only as good as the instruction behind
it. This builder used to emit one boilerplate sentence — "separate what the
reporting establishes from what buyers still have to verify" — with no figures
and no thesis, and the writer duly produced a flat walk through quotations. The
2026-W48 piece, written from a 946-character angle that named the markets, the
inventory counts and the presale percentages, read nothing like it. So the angle
is now assembled from the packet itself: the week's lead story, the figure the
reporting publishes, what the research says the market state is, and the specific
things a buyer must still verify. All of it comes from the research; none of it
is invented, and an angle with no figure is refused rather than padded.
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

# A number with a unit, a percentage or a currency, as the reporting writes it.
# The angle may only quote figures that appear in the packet, so this is what
# makes the difference between an instruction and an opinion.
_FIGURE = re.compile(
    r"(?:"
    r"\d[\d.,]*\s*(?:%|por ciento|percent)\b"
    r"|\$\s?\d[\d.,]*(?:\s*(?:USD|MXN|dollars?|pesos?|millones|million))?"
    r"|\d[\d.,]*\s*(?:mil|millones|million|unidades|units|viviendas|desarrollos|"
    r"projects?|departamentos|casas|hectáreas|hectares)\b"
    r"|\b(?:19|20)\d{2}\b"
    r")",
    re.IGNORECASE,
)

# A quantity rather than a date: this is what makes a sentence worth quoting.
_QUANTITY = re.compile(
    r"(?:"
    r"\d[\d.,]*\s*(?:%|por ciento|percent)\b"
    r"|\$\s?\d"
    r"|\d[\d.,]*\s*(?:mil|millones|million|unidades|units|viviendas|desarrollos|"
    r"projects?|departamentos|casas|hectáreas|hectares)\b"
    r")",
    re.IGNORECASE,
)


def _clean_summary(text: str) -> str:
    """The reporting's own prose, without the scraper's markdown.

    The summaries arrive with the page's headings still in them
    ("#### Quintana Roo / Cancún # Title ## Standfirst"). Passed into a brief
    they read as part of the evidence and the writer quotes them back, which is
    how a heading ends up inside an argument.
    """
    value = str(text or "")
    value = re.sub(r"#{1,6}\s*", " ", value)
    value = re.sub(r"[*_`]{2,}", " ", value)
    value = re.sub(r"\s+", " ", value)
    return value.strip()


def _figure_sentences(text: str, limit: int = 3, budget: int = 700) -> list[str]:
    """Whole sentences from the packet that state a quantity.

    A sentence, not a token: "las unidades vendidas pasaron de 3 mil 487 en 2023
    a mil 711 en 2025" is an instruction a writer can build on; "3 mil 487" on
    its own is noise. Only quantities count — a bare year is when something
    happened, and an angle that lists years reads as padding.
    """
    out: list[str] = []
    used = 0
    for raw in re.split(r"(?<=[.!?])\s+|\n+", text or ""):
        sentence = " ".join(raw.split())
        if len(sentence) < 40 or not _QUANTITY.search(sentence):
            continue
        if sentence in out:
            continue
        if used + len(sentence) > budget:
            continue
        out.append(sentence)
        used += len(sentence)
        if len(out) >= limit:
            break
    return out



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
            summary = _clean_summary(
                item.get("investor_summary") or item.get("relevance_note")
                or item.get("excerpt") or "")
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


def _packet(data_dir: Path, city: str) -> dict:
    """The research packet for one city, or {} when this run has none."""
    path = data_dir / f"{_city_key(city)}_city_research.json"
    if not path.is_file():
        return {}
    try:
        payload = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, json.JSONDecodeError):
        return {}
    return payload if isinstance(payload, dict) else {}


def _headwind(packet: dict, limit: int = 2) -> list[str]:
    rows = packet.get("headwinds") or []
    out: list[str] = []
    for row in rows[:limit]:
        text = str((row or {}).get("text") or "").strip()
        if text:
            out.append(" ".join(text.split()))
    return out


def _angle_for(*, city: str, lead: dict, packet: dict, others: list[dict]) -> str:
    """The instruction the writer is actually given.

    Assembled from the packet, never invented. It must name the markets, the
    figure the reporting publishes, what the research says the state of the
    market is, and the thing a buyer still has to check themselves. A writer
    given figures writes about figures; a writer given "separate what the
    reporting establishes from what remains unknown" writes a survey of
    quotations, which is what shipped in 2026-W49.
    """
    parts: list[str] = []
    headline = str(lead.get("title") or "").rstrip(".")
    summary = _clean_summary(lead.get("summary"))
    # Sentences that carry a quantity, from the packet's own prose. The lead
    # summary first, because it is this week's reporting; then the research's
    # market narrative, which is where the count of units and the occupancy
    # figures live.
    figures = _figure_sentences(f"{summary} {packet.get('deep_market_context') or ''}")

    parts.append(
        f"Write one argument, not a survey: {headline} means something specific for a "
        f"buyer deciding whether to commit capital in {city} this cycle, and the piece "
        "has to say what."
    )
    if figures:
        parts.append(
            "Build the argument on the figures the evidence actually states, and "
            "attribute each one to the source that states it. These are the "
            "sentences the research carries:\n- " + "\n- ".join(figures)
        )
    else:
        # No quantity anywhere in the packet: this is not a market story yet,
        # and an angle that pads the gap produces a survey. Say so instead.
        raise SystemExit(
            f"the {city} packet carries no quantity to build an argument on; "
            "refusing to write a survey of quotations from it"
        )
    market_state = str(packet.get("market_state") or "").strip()
    thesis = " ".join(str(packet.get("market_thesis") or "").split())
    if market_state or thesis:
        parts.append(
            "The research characterises this market as "
            + (f"{market_state.lower()}. " if market_state else "")
            + (thesis[:400] + (" " if thesis and not thesis.endswith(".") else "") if thesis else "")
        )
    headwinds = _headwind(packet)
    if headwinds:
        parts.append("The pressure the research documents: " + " ".join(headwinds)[:400])
    parts.append(
        "Be explicit about what the reporting does not measure: do not infer a price "
        "effect from a volume figure, and say plainly which claims are interpretation."
    )
    if len(others) >= 2:
        cities = ", ".join(sorted({story["city"] for story in others if story.get("city")}))
        parts.append(
            f"Where the week's other markets ({cities}) are reported on, use them only "
            "to compare what is measured, not to pad the piece with a roundup."
        )
    # The reader-facing requirement, and the one that makes the gate run: it is
    # read as a specification by the review pass.
    parts.append(
        "Leave the reader with three things they can act on: which numbers to demand "
        "from a developer, which documents to verify before a deposit, and what would "
        "change this reading next quarter."
    )
    return " ".join(part.strip() for part in parts if part.strip())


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
    packet = _packet(data_dir, city)
    angle = _angle_for(city=city, lead=lead, packet=packet, others=stories[1:])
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
        # Who the site writes for. The review pass reads these to check the
        # draft delivers to a reader; without them it never ran at all, which is
        # how a flat survey of quotations passed every gate.
        "business": {
            "name": "Susi MacDonald",
            "domain": "www.susimacdonald.com",
            "audience": (
                "North American and European buyers and investors deciding whether to "
                "commit capital to Riviera Maya property, who read Spanish and Mexican "
                "reporting and want to know which claims are measured and which are not"
            ),
            "topics": [
                "Riviera Maya real estate", "market risk", "due diligence",
                "land tenure", "rental economics", "new-build construction",
            ],
            "services": [
                "buyer representation", "market analysis", "property sourcing",
                "due diligence guidance", "rental-yield assessment",
            ],
            "location": "Playa del Carmen, Riviera Maya, Mexico",
            "locale": "en",
        },
        # The instruction is a specification the draft is reviewed against.
        "requirements": {
            "action": (
                "Open with the figure the reporting publishes and what it measures. "
                "Give the reader a way to compare markets that is defensible from the "
                "cited sources, name what each source does and does not establish, and "
                "close with the checks a buyer performs before a deposit."
            ),
            "why_now": f"{lead['title'][:200]} ({lead.get('published_at','')[:10]})",
            "must_link": [],
        },
        "evidence": {"source_urls": urls, "min_sources": min_sources},
        "voice": "susi",
        "target": {"mode": "auto"},
        "policy": {
            "approval": "none",
            "publish": True,
            "min_words": 900,
            "max_words": 1800,
            "fact_check_rounds": 2,
            "on_unverified": "hold",
            "deadline_seconds": 1200,
        },
        "idempotency_key": f"susi-{key}-editorial",
        "metadata": {"lead_city": city, "lead_title": lead["title"],
                     "lead_figures": _figure_sentences(str(lead.get("summary") or ""))},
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
