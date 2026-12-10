# -*- coding: utf-8 -*-
"""Scheduled freshness (S7): republish a listing when only its age moved.

Freshness is deterministic (`freshness.state_for`) and the price policy is
settled: a dated price is kept as last-seen, and only an unavailable/removed
source or an undated sheet withdraws it. What was missing is the scheduler — a
listing silently crosses the 90/365-day thresholds, or its Drive source stops
being shared, and the live page keeps showing yesterday's notice until a person
republishes it.

This module is that missing pass, built on the mechanisms that already exist:

* eligibility is the existing ``live_consumer_items`` read plus an approved MCP
  revision (no new registry, no per-tenant flag);
* the write is the existing ``publication_revisions`` + ``publication_deliveries``
  obligation, queued through the existing ``auto_update_listing`` job
  (``operations_service.queue_freshness_update``);
* the job itself is the existing ``complete_listing_publication`` workflow.

It adds exactly two things: a **classifier** that refuses to act unless the only
difference is freshness-derived, and a **bounded, dry-run-by-default pass** over
the eligible developments.

Classification
--------------
A freshness-only update must never smuggle in a fact change. The candidate is
built by ``operations_service.build_mcp_generated_payload`` (the S6 candidate);
the approved revision is ``db.get_latest_publication_revision(slug, "mcp")``.
Two comparisons decide the kind:

* **semantic** — a fact-owned field differs (the S6 ``CANDIDATE_FACT_FIELDS``, or
  a field the candidate holds ``kept_pending_review``), or the delivery field map
  differs outside the freshness fields. A semantic difference is **never**
  auto-published; it is reported ``pending_review`` for a person.
* **freshness** — the fact inputs are unchanged, and the freshness-derived fields
  the delivery owns (``notice``/``noticeEs``/``priceOnRequest``/``priceFrom``/
  ``priceTo``/``priceNote``/``priceHistory``) differ from what the live Wix item
  currently shows (the last succeeded ``wix`` publication receipt).

The second comparison is against the delivered field map, not the MCP payload:
the MCP payload does not carry the freshness fields, and the receipt is the only
offline record of the notice/price the page is actually serving. When there is no
readable receipt the pass is conservative and reports no delta.
"""
from __future__ import annotations

import logging
from collections import Counter

from . import catalog, config, db, facts, freshness, wix_service

log = logging.getLogger(__name__)

# The provenance/reading keys the classifier ignores (S7.2). They differ between
# a candidate and an approved revision with no fact change, and treating them as
# a difference would make every listing look semantic.
PROVENANCE_KEYS = frozenset({
    "candidate_basis", "resolution", "unresolved", "evidence_gaps",
    "fact_evidence", "fact_conflicts", "suppressed_readings",
    "applied_readings", "fact_readings",
})

# The fields freshness controls. A difference confined to these is a freshness
# delta and may be republished automatically; any other difference is semantic.
FRESHNESS_FIELDS = (
    "notice", "noticeEs", "priceOnRequest", "priceFrom", "priceTo",
    "priceNote", "priceHistory",
)

FRESHNESS_TRIGGER = "freshness_ageing"

# The fact-owned fields whose mirror lives at the payload top level as well
# (same set the candidate builder mirrors).
_MIRRORED_FIELDS = frozenset(catalog._CANDIDATE_MIRRORED_FIELDS)


def freshness_idempotency_key(dev_slug: str, source_revision, freshness_state: str) -> str:
    """The deterministic key for one (development, revision, freshness state).

    A replay of the same decision returns the same job; a newer approved revision
    or a moved freshness state produces a different key and a new decision.
    """
    return f"freshness:{dev_slug}:{source_revision}:{freshness_state}"


def _candidate_payload(dev_slug: str) -> dict:
    from . import operations_service

    return operations_service.build_mcp_generated_payload(dev_slug)


def _fact_value(payload: dict, field: str):
    structured = payload.get("structured")
    structured = structured if isinstance(structured, dict) else {}
    value = structured.get(field)
    if value is None and field in _MIRRORED_FIELDS:
        value = payload.get(field)
    return value


def _fact_field_diff(candidate: dict, approved: dict) -> list[str]:
    """Fact-owned fields whose candidate value differs from the approved one.

    ``kept_pending_review`` fields are included even though their value equals the
    approved one: the fresh evidence withheld the fact, so it is a review item,
    not a freshness delta.
    """
    changed: list[str] = []
    for field in catalog.CANDIDATE_FACT_FIELDS:
        if not facts.values_equal(_fact_value(candidate, field),
                                  _fact_value(approved, field)):
            changed.append(field)
    structured = candidate.get("structured")
    structured = structured if isinstance(structured, dict) else {}
    basis = structured.get("candidate_basis")
    basis = basis if isinstance(basis, dict) else {}
    pending = [
        str(item.get("field")) for item in basis.get("kept_pending_review") or []
        if isinstance(item, dict) and item.get("field")
    ]
    return sorted(set(changed) | set(pending))


def _delivery_fields(dev: dict, payload: dict):
    """The Wix ``Listings`` field map for one payload, or None when it cannot map."""
    try:
        return wix_service.build_listings_fields(dev, payload)
    except Exception:  # noqa: BLE001 - a listing that cannot map is not actionable
        log.exception("could not build delivery fields for %s", dev.get("slug"))
        return None


def _delivery_field_diff(dev: dict, candidate: dict, approved: dict) -> list[str]:
    """Delivery fields, outside the freshness set, that a write would change."""
    candidate_fields = _delivery_fields(dev, candidate)
    approved_fields = _delivery_fields(dev, approved)
    if candidate_fields is None or approved_fields is None:
        return []
    keys = set(candidate_fields) | set(approved_fields)
    return sorted(
        key for key in keys
        if key not in FRESHNESS_FIELDS
        and wix_service._differs(candidate_fields.get(key), approved_fields.get(key))
    )


def _live_freshness_fields(dev_slug: str):
    """The freshness fields the live Wix item shows, or None when unreadable.

    Only a Headless ``Listings`` receipt (it carries ``slug``) is trusted; an
    Editor ``Recipes`` receipt is a different field shape and is ignored.
    """
    receipt = db.get_latest_publication_for_target(dev_slug, "wix")
    payload = (receipt or {}).get("payload")
    if not isinstance(payload, dict) or "slug" not in payload:
        return None
    return payload


def _freshness_value_differs(left, right) -> bool:
    """Whether two freshness field values differ, treating absent as empty.

    ``build_listings_fields`` drops empty values, so a fresh listing has no
    ``notice`` key on either side. A missing key and an empty string are the same
    "nothing to say" state, not a change.
    """
    if left in (None, "") and right in (None, ""):
        return False
    return wix_service._differs(left, right)


def _freshness_field_diff(dev: dict, candidate: dict, live: dict) -> list[str]:
    candidate_fields = _delivery_fields(dev, candidate)
    if candidate_fields is None:
        return []
    return sorted(
        key for key in FRESHNESS_FIELDS
        if _freshness_value_differs(candidate_fields.get(key), live.get(key))
    )


def classify(dev_slug: str, *, candidate_payload: dict | None = None,
             approved_payload: dict | None = None, now=None) -> dict:
    """Classify one development's candidate against its approved revision.

    Returns ``kind`` in ``{none, freshness, semantic, no_revision}`` plus the
    freshness-derived differences and the semantic differences.
    """
    dev = db.get_development(dev_slug)
    if not dev:
        raise ValueError(f"unknown development: {dev_slug}")
    approved_revision = db.get_latest_publication_revision(dev_slug, "mcp")
    if not approved_revision or not isinstance(approved_revision.get("payload"), dict):
        return {
            "dev_slug": dev_slug, "kind": "no_revision", "semantic": [],
            "freshness": [], "source_revision": None, "freshness_state": None,
            "price_gain": False, "price_loss": False,
        }
    approved = (approved_payload if isinstance(approved_payload, dict)
                else approved_revision["payload"])
    candidate = (candidate_payload if isinstance(candidate_payload, dict)
                 else _candidate_payload(dev_slug))

    semantic = sorted(set(_fact_field_diff(candidate, approved))
                      | set(_delivery_field_diff(dev, candidate, approved)))
    state = freshness.state_for(dev_slug, now=now)
    live = _live_freshness_fields(dev_slug)
    fresh_fields = _freshness_field_diff(dev, candidate, live) if live else []

    candidate_fields = _delivery_fields(dev, candidate) or {}
    price_gain = bool(
        live and live.get("priceFrom") in (None, "")
        and candidate_fields.get("priceFrom") not in (None, "")
    )
    price_loss = bool(
        live and live.get("priceFrom") not in (None, "")
        and candidate_fields.get("priceFrom") in (None, "")
    )
    kind = "semantic" if semantic else ("freshness" if fresh_fields else "none")
    return {
        "dev_slug": dev_slug, "kind": kind,
        "semantic": semantic, "freshness": fresh_fields,
        "source_revision": int(approved_revision["id"]),
        "freshness_state": state["state"],
        "price_gain": bool(price_gain), "price_loss": bool(price_loss),
    }


def eligible_developments(*, limit: int | None = None) -> list[dict]:
    """Active developments with a live ``Listings`` link and an approved revision."""
    rows = db.get_conn().execute(
        """SELECT DISTINCT l.dev_slug AS slug
             FROM wix_links l
             JOIN publication_revisions r
               ON r.dev_slug = l.dev_slug AND r.target = 'mcp'
              AND r.status = 'succeeded'
            WHERE l.link_state = 'linked'
            ORDER BY l.dev_slug"""
    ).fetchall()
    result: list[dict] = []
    for row in rows:
        slug = row["slug"]
        dev = db.get_development(slug)
        if not dev or (dev.get("lifecycle_state") or "active") != "active":
            continue
        if not wix_service.is_listing_target(db.get_wix_link(slug)):
            continue
        result.append(dev)
        if limit is not None and len(result) >= int(limit):
            break
    return result


def _review_refused(dev_slug: str) -> bool:
    """Whether a stored ``refuse`` decision covers this listing's candidate.

    The packet is built from the same S6 candidate the review and
    `assert_publishable` use (§3d S9), so a refusal is matched against the
    payload that would be published. A refusal blocks the update; any other
    decision (including ``needs_evidence``) is left to the publication boundary,
    which needs an approving decision for an automatic path.
    """
    from . import listing_review

    try:
        packet = listing_review.build_packet(dev_slug, payload=_candidate_payload(dev_slug))
    except Exception:  # noqa: BLE001 - an unbuildable packet is not a refusal
        log.exception("could not build a review packet for %s", dev_slug)
        return False
    stored = db.get_listing_review_decision(
        dev_slug, packet.get("input_hash"), listing_review.REVIEW_VERSION,
    )
    return bool(stored and str(stored.get("decision")) == "refuse")


def run_pass(*, dry_run: bool | None = None, cap: int | None = None,
             actor: str = "freshness-scheduler", now=None,
             slugs: list[str] | None = None) -> dict:
    """Run one bounded freshness pass over the eligible developments.

    A disabled scheduler is a **no-op, not a dry run**. With
    ``MCP_FRESHNESS_SCHEDULE_ENABLED`` false and no explicit ``dry_run`` the pass
    returns ``{"skipped": "disabled", ...}`` before building any candidate or
    delivery field: the hourly scanner must not spend a full classification pass
    that writes nothing and helps nobody. An explicit ``dry_run=True`` (the
    operator census, or a deliberate preview) still runs the full classification,
    writing nothing. When enabled, ``MCP_FRESHNESS_SCHEDULE_CAP`` (a global
    number) bounds how many updates one pass may queue.
    """
    if cap is None:
        cap = config.FRESHNESS_SCHEDULE_CAP
    try:
        cap = max(0, int(cap))
    except (TypeError, ValueError):
        cap = 0

    if dry_run is None:
        if not config.FRESHNESS_SCHEDULE_ENABLED:
            return {
                "dry_run": True, "skipped": "disabled", "cap": cap,
                "eligible": 0, "queued": 0, "counts": {}, "results": [],
            }
        dry_run = False

    from . import operations_service

    if slugs is None:
        targets = [dev["slug"] for dev in eligible_developments()]
    else:
        targets = [str(slug) for slug in slugs]

    counts: Counter = Counter()
    results: list[dict] = []
    queued = 0
    for slug in targets:
        try:
            verdict = classify(slug, now=now)
        except Exception as exc:  # noqa: BLE001 - one bad listing never stops the pass
            log.exception("freshness classification failed for %s", slug)
            counts["error"] += 1
            results.append({"slug": slug, "reason": "error",
                            "error": str(exc)[:200]})
            continue
        reason = verdict["kind"]
        if verdict["kind"] == "semantic":
            reason = "pending_review"
        elif verdict["kind"] == "freshness":
            if _review_refused(slug):
                reason = "refused"
            elif dry_run:
                reason = "freshness"
            elif queued >= cap:
                reason = "capped"
            else:
                outcome = operations_service.queue_freshness_update(
                    slug, source_revision=verdict["source_revision"],
                    freshness_state=verdict["freshness_state"], actor=actor,
                )
                reason = str(outcome.get("status") or "error")
                if reason == "queued":
                    queued += 1
        counts[reason] += 1
        results.append({
            "slug": slug, "reason": reason,
            "semantic": verdict.get("semantic") or [],
            "freshness": verdict.get("freshness") or [],
            "price_gain": bool(verdict.get("price_gain")),
            "price_loss": bool(verdict.get("price_loss")),
        })
    return {
        "dry_run": bool(dry_run), "cap": cap, "eligible": len(targets),
        "queued": queued, "counts": dict(counts), "results": results,
    }


def census(*, now=None, slugs: list[str] | None = None) -> dict:
    """Counts-only summary of a dry pass, for an operator report.

    No slug list and no private text: the same shape whether it ran over the
    whole fleet or one development.
    """
    report = run_pass(dry_run=True, now=now, slugs=slugs)
    counts = report["counts"]
    results = report["results"]
    # Price/notice changes are reported among the freshness-only listings — the
    # ones the pass would actually republish — not among the pending-review set,
    # which is never auto-published.
    actionable = [item for item in results if item.get("reason") == "freshness"]
    return {
        "eligible": report["eligible"],
        "no_change": counts.get("none", 0),
        "freshness_only": counts.get("freshness", 0),
        "pending_review": counts.get("pending_review", 0),
        "refused": counts.get("refused", 0),
        "no_revision": counts.get("no_revision", 0),
        "errors": counts.get("error", 0),
        "price_gain": sum(1 for item in actionable if item.get("price_gain")),
        "price_loss": sum(1 for item in actionable if item.get("price_loss")),
        "notice_change": sum(
            1 for item in actionable
            if any(field in ("notice", "noticeEs")
                   for field in item.get("freshness") or [])
        ),
        # How many listings show a freshness drift of any kind, whether or not a
        # semantic difference also blocks them (for the census narrative).
        "notice_change_any": sum(
            1 for item in results
            if any(field in ("notice", "noticeEs")
                   for field in item.get("freshness") or [])
        ),
    }
