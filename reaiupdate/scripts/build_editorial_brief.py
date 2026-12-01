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



# ── The angle is the brief ────────────────────────────────────────────────
# A model told only "separate what the reporting establishes from what remains
# unknown" writes a survey of quotations, because that is exactly what it was
# asked for. An angle that names the markets, the figures the reporting states
# and the thesis the research supports is what 2026-W48 was written from, and it
# produced an analysis. Every clause is read from the city's own packet; nothing
# is invented, and a packet with no quantity is refused rather than padded.

# A number with a unit, a percentage or a currency, as the reporting writes it.
_QUANTITY = re.compile(
    r"(?:"
    r"\d[\d.,]*\s*(?:%|por ciento|percent)\b"
    r"|\$\s?\d"
    r"|\d[\d.,]*\s*(?:mil|millones|million|unidades|units|viviendas|desarrollos|"
    r"projects?|departamentos|casas|hect[aá]reas|hectares)\b"
    r")",
    re.IGNORECASE,
)


def _packet(data_dir: Path, city: str) -> dict:
    """The city's research packet, or {} when this run has none."""
    path = data_dir / f"{_city_key(city)}_city_research.json"
    if not path.is_file():
        return {}
    try:
        payload = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, json.JSONDecodeError):
        return {}
    return payload if isinstance(payload, dict) else {}


def _clean_summary(text: object) -> str:
    """The reporting's own prose, without the scraper's markdown."""
    value = re.sub(r"#{1,6}\s*", " ", str(text or ""))
    value = re.sub(r"[*_`]{2,}", " ", value)
    return re.sub(r"\s+", " ", value).strip()


def _past_headline(text: str, headline: str) -> str:
    """The article's prose, with its own headline and byline removed.

    A news summary arrives as the page's opening, headline included. Copied into
    a brief it reads as padding and the writer quotes the headline back as
    evidence. When the headline appears near the start, everything before it is
    dropped; the byline that usually follows is dropped too.
    """
    body = (text or "").strip()
    needle = (headline or "").strip()
    if needle:
        at = body.find(needle)
        if 0 <= at <= 200:
            body = body[at + len(needle):]
    # "Por Gustavo Escalante 29 de nov de 2026" and its English equivalents.
    body = re.sub(r"^\s*(?:Por|By)\s+[^.]{0,80}?\b(?:19|20)\d{2}\b\s*", "", body)
    return body.strip()


def _mention(line: str, headline: str) -> str:
    """A research bullet, cut to whole sentences and to a readable length."""
    text = _past_headline(line, headline)
    sentences = re.split(r"(?<=[.!?])\s+", text)
    kept = ""
    for sentence in sentences:
        candidate = f"{kept} {sentence}".strip()
        if kept and len(candidate) > 420:
            break
        kept = candidate
    return kept.strip()


def _figure_sentences(text: str, headline: str, limit: int = 3,
                      budget: int = 900) -> list[str]:
    """Whole sentences from the packet that state a quantity.

    A sentence, not a token: "las unidades vendidas pasaron de 3 mil 487 en 2023
    a mil 711 en 2025" is an instruction a writer can build on; "3 mil 487" on
    its own is noise, and a bare year is a date rather than a quantity.
    """
    out: list[str] = []
    used = 0
    for raw in re.split(r"(?<=[.!?])\s+|\n+", text or ""):
        sentence = " ".join(raw.split())
        if len(sentence) < 40 or not _QUANTITY.search(sentence) or sentence in out:
            continue
        sentence = _mention(sentence, headline)
        if len(sentence) < 40 or sentence in out:
            continue
        if used + len(sentence) > budget:
            continue
        out.append(sentence)
        used += len(sentence)
        if len(out) >= limit:
            break
    return out



def _research_context(packet: dict, city: str) -> str:
    """What the research already understands, in its own words.

    This is the half of the pipeline that was being thrown away. The weekly
    research reaches a thesis for each city, with the context behind it, the
    position it supports and the pressure it documents — all of it in English,
    all of it already analysed. The brief used to pass twelve URLs instead, so
    the writer met Spanish newspaper pages with no understanding to write from
    and could only quote them.

    It is handed over as context, not as a rule book: the writer is told what the
    research concluded and left to decide what the piece argues. Nothing here is
    a claim about the world that the research did not make first.
    """
    parts: list[str] = []

    def add(label: str, value: object, limit: int = 1400) -> None:
        text = " ".join(str(value or "").split())
        if text:
            parts.append(f"{label}: {text[:limit]}")

    add("The market as the research reads it", packet.get("market_state"))
    add("The thesis", packet.get("market_thesis"))
    add("The context behind it", packet.get("deep_market_context"), 2200)
    add("The position it supports", packet.get("investment_position"))
    add("The regulatory picture", packet.get("regulatory_outlook"), 1200)

    for label, key in (("Headwinds", "headwinds"), ("Tailwinds", "tailwinds")):
        rows = [
            " ".join(str(row.get("text") or "").split())
            for row in (packet.get(key) or [])
            if isinstance(row, dict) and str(row.get("text") or "").strip()
        ]
        if rows:
            parts.append(f"{label}:" + "".join(f"\n- {row[:320]}" for row in rows[:6]))

    neighborhoods = packet.get("neighborhood_analysis") or {}
    if isinstance(neighborhoods, dict) and neighborhoods:
        rows = [
            f"{name}: {' '.join(str(text).split())[:200]}"
            for name, text in list(neighborhoods.items())[:5]
            if str(text or "").strip()
        ]
        if rows:
            parts.append("Neighbourhoods:" + "".join(f"\n- {row}" for row in rows))

    gaps = [str(gap).strip() for gap in (packet.get("gaps") or []) if str(gap).strip()]
    if gaps:
        parts.append(
            "What the research could not establish (say so rather than filling it):"
            + "".join(f"\n- {gap[:220]}" for gap in gaps[:6])
        )

    if not parts:
        return ""
    return (
        f"The research behind this week's {city} piece, as the analyst who did it "
        "recorded it:\n" + "\n".join(parts)
    )


def _angle_for(*, city: str, lead: dict, packet: dict) -> str:
    """The instruction the writer is actually given, assembled from the packet."""
    headline = str(lead.get("title") or "").rstrip(".")
    summary = _clean_summary(lead.get("summary"))
    figures = _figure_sentences(
        f"{_past_headline(summary, headline)} {packet.get('deep_market_context') or ''}",
        headline,
    )
    if not figures:
        raise SystemExit(
            f"the {city} packet carries no quantity to build an argument on; "
            "refusing to write a survey of quotations from it"
        )

    parts = [
        f"Write one argument, not a survey: {headline} means something specific "
        f"for a buyer deciding whether to commit capital in {city} this cycle, "
        "and the piece has to say what.",
        "Build the argument on the figures the evidence actually states, and "
        "attribute each one to the source that states it. These are the "
        "sentences the research carries:\n- " + "\n- ".join(figures),
    ]
    state = str(packet.get("market_state") or "").strip()
    thesis = " ".join(str(packet.get("market_thesis") or "").split())
    if state or thesis:
        parts.append(
            "The research characterises this market as "
            + (f"{state.lower()}. " if state else "")
            + thesis[:400]
        )
    headwinds = [
        _mention(" ".join(str(row.get("text") or "").split()), headline)
        for row in (packet.get("headwinds") or [])[:2]
        if isinstance(row, dict) and str(row.get("text") or "").strip()
    ]
    headwinds = [row for row in headwinds if row]
    if headwinds:
        parts.append("The pressure the research documents: " + " ".join(headwinds))
    parts.append(
        "Be explicit about what the reporting does not measure: do not infer a "
        "price effect from a volume figure, and say plainly which claims are "
        "interpretation."
    )
    parts.append(
        "Leave the reader with three things they can act on: which numbers to "
        "demand from a developer, which documents to verify before a deposit, "
        "and what would change this reading next quarter."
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
    angle = _angle_for(city=city, lead=lead, packet=_packet(data_dir, city))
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
        "evidence": {
            "source_urls": urls,
            "min_sources": min_sources,
            # The analysis the research already did, so the writer writes from
            # understanding rather than only from what it can quote.
            "context": _research_context(_packet(data_dir, city), city),
        },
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
