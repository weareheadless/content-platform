# -*- coding: utf-8 -*-
"""Freshness: a listing has exactly as much standing as the evidence under it.

A listing asserts a position *in the present tense* — this price, this availability,
this judgement. An article may be a little stale and still be a good article; a
listing with a two-year-old price is not stale prose, it is a false claim. That
asymmetry is why this predicate exists (`docs/ARCHITECTURE.md` §4.2).

The rule is about **evidence age, not cause**. A development whose Drive folder
stopped being shared, one whose developer simply never sent a new sheet, and one
whose price list is a year old all reach the same state by the same route: nobody
can show that the figure is current. So the gate never asserts *why* — "the
developer stopped sharing" is a fact about a folder we can prove, while
"the developer went bankrupt" is a guess we must never publish.

Three states, and `absent` is not a failure:

- `fresh`   — evidence under 90 days: full analysis, verdict, rating.
- `stale`   — dated evidence older than 90 days: the price is still written,
              with the date it was last seen and a request to confirm it. The
              analysis stands as a position *as of* that date; a verdict survives
              only while the evidence is under a year old.
- `expired` — the source is unavailable or removed, or there is no dated sheet:
              we cannot date the price we hold, so no price is asserted. The page
              says no recent information is available and asks the reader to
              contact us for an update.

Age never withdraws a price by itself. A price we can date is a last-seen price,
and saying so is more useful than hiding it; a price we cannot date is not a
price we can stand behind.

That last state is commercially useful rather than a liability: a listing that
asks for a current price is a reason to contact.

This module is pure. It reads the dates already stored and returns a state; it
writes nothing and calls nothing.
"""
from __future__ import annotations

from datetime import datetime, timedelta, timezone

from . import db

# The price-freshness threshold is the document's, not tuned to today's corpus.
FRESH_DAYS = 90
# A verdict is a present-tense claim and does not survive this; the *price* does,
# as a dated last-seen figure (`stale`).
VERDICT_DAYS = 365
# Kept as the historical name: callers and docs refer to the one-year horizon.
STALE_DAYS = VERDICT_DAYS

FRESH = "fresh"
STALE = "stale"
EXPIRED = "expired"

# Evidence kinds a listing's claims rest on, strongest first. A price list is the
# one that decides the price; availability decides what is still for sale.
EVIDENCE_TYPES = ("price_list", "availability_map", "brochure", "technical_specs")

# What a listing says about its own information, in each published language.
# Not fresh is a call to action, not a caution: the reader is asked to contact us
# for an update. It states the age of what we hold and never a cause — "the
# developer is not sharing" was a guess for every listing whose documents are
# merely old, and a cause is exactly what this gate must not assert.
STATE_TEXT = {
    FRESH: "Prices current.",
    STALE: ("Last seen price on {as_of}. "
            "Please contact us to confirm current prices and availability."),
    EXPIRED: ("No recent information is available for this development. "
              "Please contact us for an update."),
}
STATE_TEXT_ES = {
    FRESH: "Precios vigentes.",
    STALE: ("Último precio visto el {as_of}. "
            "Contáctanos para confirmar precios y disponibilidad actuales."),
    EXPIRED: ("No hay información reciente de este desarrollo. "
              "Contáctanos para recibir una actualización."),
}


def notice(state: dict) -> dict[str, str]:
    """The listing notice for a freshness state: `{"en": ..., "es": ...}`, or empty.

    Fresh listings carry no notice. Stale and expired carry the same call to
    action on every consumer, so Wix and Casamigo cannot drift apart.
    """
    kind = state.get("state")
    if kind not in (STALE, EXPIRED):
        return {}
    as_of = state.get("as_of") or ""
    if kind == STALE and not as_of:
        kind = EXPIRED
    return {"en": STATE_TEXT[kind].format(as_of=as_of),
            "es": STATE_TEXT_ES[kind].format(as_of=as_of)}


def _parse(value: str | None) -> datetime | None:
    text = str(value or "").strip()
    if not text:
        return None
    for fmt in ("%Y-%m-%dT%H:%M:%S.%fZ", "%Y-%m-%dT%H:%M:%SZ", "%Y-%m-%dT%H:%M:%S",
                "%Y-%m-%d %H:%M:%S", "%Y-%m-%d"):
        try:
            parsed = datetime.strptime(text.replace("+00:00", "Z"), fmt)
        except ValueError:
            continue
        return parsed.replace(tzinfo=timezone.utc)
    return None


def newest_evidence(slug: str, *, conn=None) -> dict:
    """The most recent dated evidence for a development, and what kind it is.

    A `modified_time` is the file's own date in the source drive, which is the
    closest thing to "when the developer issued this" that we hold. `extracted_at`
    is deliberately not used: when we read a document says nothing about how old
    its contents are.
    """
    rows = (conn or db.get_conn()).execute(
        f"""SELECT COALESCE(NULLIF(doc_type_override, ''), doc_type), drive_name, modified_time
            FROM documents
            WHERE dev_slug=? AND COALESCE(NULLIF(doc_type_override, ''), doc_type)
                  IN ({",".join("?" * len(EVIDENCE_TYPES))})
              AND publicly_shareable=1
              AND lower(trim(COALESCE(relevance, ''))) NOT IN ('mismatch','review')
              AND modified_time IS NOT NULL AND modified_time <> ''
            ORDER BY modified_time DESC""",
        (slug, *EVIDENCE_TYPES),
    ).fetchall()
    for doc_type, drive_name, modified_time in rows:
        when = _parse(modified_time)
        if when:
            return {"document": drive_name, "doc_type": doc_type,
                    "as_of": when.date().isoformat(), "when": when}
    return {}


def state_for(slug: str, *, now: datetime | None = None, conn=None) -> dict:
    """The freshness state of one development, with the date it rests on.

    A development whose source stopped sharing is expired regardless of the age of
    its documents: we cannot know whether what we hold is still true, and pretending
    a recent-looking file is current is the failure this gate exists to prevent.
    """
    now = now or datetime.now(timezone.utc)
    source = db.get_development_source_state(slug, conn=conn) or {}
    if source.get("state") == "stale":
        return {
            "state": EXPIRED,
            "as_of": source.get("as_of"),
            "age_days": None,
            "document": None,
            "doc_type": None,
            "reason": source.get("reason") or "the source is not sharing this development",
            "verdict_allowed": False,
            "source_state": "stale",
            "text": STATE_TEXT[EXPIRED].format(as_of=source.get("as_of") or ""),
            "text_es": STATE_TEXT_ES[EXPIRED].format(as_of=source.get("as_of") or ""),
        }
    # A Drive folder that has stopped answering (repeated 404 after the scan's
    # failure threshold, `drive_scan_state.source_health='unreachable'`) is the
    # developer no longer sharing it (owner, 2026-12-22): the listing expires
    # the same way. It recovers by itself on the first complete scan.
    scan = db.get_drive_scan_state(slug, conn=conn) or {}
    if scan.get("source_health") == "unreachable":
        since = str(scan.get("first_failure_at") or "")[:10] or None
        return {
            "state": EXPIRED,
            "as_of": since,
            "age_days": None,
            "document": None,
            "doc_type": None,
            "reason": "the source folder is no longer shared",
            "verdict_allowed": False,
            "source_state": "unreachable",
            "text": STATE_TEXT[EXPIRED].format(as_of=since or ""),
            "text_es": STATE_TEXT_ES[EXPIRED].format(as_of=since or ""),
        }
    evidence = newest_evidence(slug, conn=conn)
    if not evidence:
        return {"state": EXPIRED, "as_of": None, "age_days": None,
                "document": None, "reason": "no dated price list or brochure",
                "verdict_allowed": False, "text": STATE_TEXT[EXPIRED].format(as_of=""),
                "text_es": STATE_TEXT_ES[EXPIRED].format(as_of="")}

    age_days = (now - evidence["when"]).days
    if age_days <= FRESH_DAYS:
        state = FRESH
    else:
        # Dated evidence never withdraws the price by itself. It is written as a
        # last-seen figure and the notice carries its date; only an unavailable
        # source or an undated sheet reaches `expired`.
        state = STALE
    return {
        "state": state,
        "as_of": evidence["as_of"],
        "age_days": age_days,
        "document": evidence["document"],
        "doc_type": evidence["doc_type"],
        "reason": f"newest evidence is {age_days} days old",
        # A verdict is a claim about the present tense; it cannot survive
        # evidence older than a year, and it must not be asserted without one.
        # The price is different: it is published as a dated last-seen value.
        "verdict_allowed": age_days <= VERDICT_DAYS,
        "price_is_stale": state == STALE,
        "text": STATE_TEXT[state].format(as_of=evidence["as_of"]),
        "text_es": STATE_TEXT_ES[state].format(as_of=evidence["as_of"]),
    }


def state_from_date(as_of: str | None, *, now: datetime | None = None) -> str:
    """The state implied by one evidence date, for callers holding only the date."""
    now = now or datetime.now(timezone.utc)
    when = _parse(as_of)
    if when is None:
        return EXPIRED
    age_days = (now - when).days
    if age_days <= FRESH_DAYS:
        return FRESH
    return STALE


def summary(*, now: datetime | None = None) -> dict:
    """Every development's state, for a coverage report.

    Counting by state is how "how much of the catalogue can we stand behind?"
    becomes a number instead of an argument.
    """
    counts = {FRESH: 0, STALE: 0, EXPIRED: 0}
    worst: list[dict] = []
    for row in db.get_conn().execute("SELECT slug FROM developments"):
        result = state_for(row["slug"], now=now)
        counts[result["state"]] += 1
        worst.append({"slug": row["slug"], **{k: result[k] for k in ("state", "as_of", "age_days")}})
    worst.sort(key=lambda item: (item["age_days"] is None, -(item["age_days"] or 0)))
    return {"counts": counts, "total": sum(counts.values()), "oldest": worst[:20]}
