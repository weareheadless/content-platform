# -*- coding: utf-8 -*-
"""Operations-dashboard projections, drafts, and publication boundaries.

This module deliberately sits above the existing catalog services.  Source
observations and extracted values remain immutable inputs; operator changes are
stored as draft overrides and publication consumes the stored snapshot.
"""
from __future__ import annotations

import copy
import hashlib
import html
import json
import logging
import socket
import threading
from html.parser import HTMLParser
from pathlib import Path
from urllib.parse import quote, urlparse

from . import catalog, config, db, development_service, extract_info, facts, job_service, links, normalize
from . import investment_analysis_service
from . import publication_snapshot
from . import read_write_check
from . import wix_service
from .html_utils import escape_html_text

log = logging.getLogger(__name__)

SCHEMA_VERSION = "ops.v1"
SOURCE_KIND = "basetotal_drive"
LISTING_PUBLICATION_JOB = "publish_listing"
AUTOMATIC_LISTING_UPDATE_JOB = "auto_update_listing"
LISTING_REVIEW_JOB = "listing_review"
LISTING_PUBLICATION_CONFIRMATION_PREFIX = "publish-listing:"
FULL_REPUBLISH_CONFIRMATION_PREFIX = "full-republish:"
OVERVIEW_REFRESH_CONFIRMATION_PREFIX = "refresh-overview:"
NEIGHBORHOOD_REFRESH_CONFIRMATION_PREFIX = "refresh-neighborhood:"
BROCHURE_REFRESH_CONFIRMATION_PREFIX = "refresh-brochure:"
# Bump when source_grounded_listing_introduction changes so an approved
# Overview refresh is not deduplicated against output from an earlier writer.
OVERVIEW_REFRESH_WRITER_VERSION = "4"
AUTOMATIC_LISTING_UPDATE_CONFIRMATION_PREFIX = "automatic-update:"
# §3f S12: one automatic review per review input hash. The key is durable, so a
# candidate the automation already reviewed is never reviewed automatically again.
AUTOMATIC_LISTING_REVIEW_IDEMPOTENCY_PREFIX = "automatic-listing-review:"
LISTING_REVIEW_APPROVALS = {"approve", "approve_with_omissions"}
LISTING_REVIEW_BLOCKED_CASE = "listing_review_blocked"
LISTING_PUBLICATION_WORKFLOW = "listing_publication_v1"
READ_WRITE_CHECK_FLOW = "read_write_check"
READ_WRITE_CHECK_FLOW_VERSION = "3"
# Local link-table identity. ``webflow_development_links`` keeps its historical
# name: it records each development's migrated Webflow collection item, and
# Casamigo's public slugs are those migrated slugs. It is local identity only;
# nothing here fetches, creates or rewrites a remote item.
MCP_COLLECTION = "mcp_developments"
PROPERTY_COLLECTION = "property_listings"
REVIEWED_LINK_STATES = {"verified", "sync_error"}
SOURCE_EVENTS = {
    "source_changes_available", "file_added", "file_changed", "file_removed",
    "images_added", "price_list_added", "price_list_changed",
}
FATAL_REVIEW_CASES = {
    "duplicate_root", "shared_parent", "identity_mismatch", "unreachable_source",
    "pipeline_failure", "validation_failure",
}
MCP_RICH_KEYS = {"description", "summary"}
_IMAGE_SUFFIXES = (".jpg", ".jpeg", ".png", ".webp")
_VIDEO_SUFFIXES = (".mp4", ".mov", ".webm", ".avi", ".mpeg")
_DOCUMENT_TYPES = {
    "brochure", "price_list", "availability_map", "financing_plan",
    "developer_profile", "technical_specs", "finishes_list", "master_plan",
    "promo",
}


class PublicationBlocked(ValueError):
    """The one-click action is unsafe until the operator fixes blockers."""

    def __init__(self, dev_slug: str, blockers: list[dict]):
        self.dev_slug = dev_slug
        self.blockers = blockers
        summary = "; ".join(
            item.get("message") or item.get("code") or "Review required"
            for item in blockers
        ) or "Listing publication is not ready"
        super().__init__(summary)


class PublicationReviewRequired(RuntimeError):
    """A worker reached a safe stop that needs an operator decision."""

    def __init__(self, summary: str, *, progress: dict | None = None,
                 review_case: dict | None = None):
        self.summary = summary
        self.progress = progress or {}
        self.review_case = review_case
        super().__init__(summary)


class PublicationReviewBlocked(ValueError):
    """The listing review does not authorize this payload (§3c S8).

    Raised by `assert_publishable` at every path that creates an approved
    revision or queues a consumer. A `ValueError` subclass so existing callers
    that guard with `ValueError` keep working; the attributes let a caller report
    the decision and the reason without a traceback.
    """

    def __init__(self, dev_slug: str, *, decision: str | None, reason: str,
                 input_hash: str | None = None):
        self.dev_slug = dev_slug
        self.decision = decision
        self.reason = reason
        self.input_hash = input_hash
        label = decision or "no_review"
        super().__init__(f"listing publication blocked ({label}): {reason}")


def _now() -> str:
    from datetime import datetime, timezone
    return datetime.now(timezone.utc).isoformat()


def envelope(data: dict) -> dict:
    return {"schema_version": SCHEMA_VERSION, "as_of": _now(), **data}


class _SafeHTMLParser(HTMLParser):
    """Small allow-list sanitizer for generated/editor rich text."""

    _TAGS = {"p", "br", "strong", "b", "em", "i", "ul", "ol", "li", "a"}

    def __init__(self):
        super().__init__(convert_charrefs=True)
        self.parts: list[str] = []
        self.stack: list[str] = []
        self.blocked = 0

    def handle_starttag(self, tag: str, attrs):
        tag = tag.lower()
        if tag not in self._TAGS:
            self.blocked += 1
            return
        if self.blocked:
            return
        if tag == "a":
            href = dict(attrs).get("href", "")
            parsed = urlparse(href)
            if parsed.scheme not in {"", "http", "https"}:
                href = ""
            attr = f' href="{html.escape(href, quote=True)}"' if href else ""
            self.parts.append(f"<a{attr}>")
        elif tag == "br":
            self.parts.append("<br>")
        else:
            self.parts.append(f"<{tag}>")
        self.stack.append(tag)

    def handle_startendtag(self, tag: str, attrs):
        self.handle_starttag(tag, attrs)
        if tag.lower() in self._TAGS and self.stack and self.stack[-1] == tag.lower():
            self.handle_endtag(tag)

    def handle_endtag(self, tag: str):
        tag = tag.lower()
        if self.blocked:
            self.blocked -= 1
            return
        if tag not in self._TAGS or tag == "br":
            return
        if tag in self.stack:
            while self.stack:
                current = self.stack.pop()
                self.parts.append(f"</{current}>")
                if current == tag:
                    break

    def handle_data(self, data: str):
        if not self.blocked:
            self.parts.append(escape_html_text(data))

    def result(self) -> str:
        while self.stack:
            self.parts.append(f"</{self.stack.pop()}>")
        return "".join(self.parts)


def sanitize_rich_html(value: str | None) -> str:
    parser = _SafeHTMLParser()
    parser.feed(str(value or ""))
    parser.close()
    return parser.result()


def _sanitize(value, key: str | None = None):
    if isinstance(value, dict):
        return {str(k): _sanitize(v, str(k)) for k, v in value.items()}
    if isinstance(value, list):
        return [_sanitize(item, key) for item in value]
    if isinstance(value, str) and key in MCP_RICH_KEYS:
        return sanitize_rich_html(value)
    return value


def _merge(base, overrides):
    if not isinstance(overrides, dict):
        return copy.deepcopy(overrides)
    result = copy.deepcopy(base) if isinstance(base, dict) else {}
    for key, value in overrides.items():
        if value is None:
            result.pop(key, None)
        elif isinstance(value, dict) and isinstance(result.get(key), dict):
            result[key] = _merge(result[key], value)
        else:
            result[key] = copy.deepcopy(value)
    return result


def content_hash(payload: dict) -> str:
    encoded = json.dumps(payload, sort_keys=True, separators=(",", ":"), ensure_ascii=True)
    return hashlib.sha256(encoded.encode("utf-8")).hexdigest()


def _dev(dev_slug: str) -> dict:
    dev = db.get_development(dev_slug)
    if not dev:
        raise ValueError(f"unknown development: {dev_slug}")
    return dev


def _has_confirmed_location(dev: dict) -> bool:
    try:
        latitude = float(dev.get("gmaps_lat"))
        longitude = float(dev.get("gmaps_lng"))
    except (TypeError, ValueError):
        return False
    return -90 <= latitude <= 90 and -180 <= longitude <= 180


def build_mcp_generated_payload(dev_slug: str) -> dict:
    """The generated MCP payload a draft and an automatic update consume.

    This is the candidate builder (§3a 6.3): fresh facts, with any fact-owned
    field the fresh composition withheld kept from the approved revision and
    marked `pending_review`. It is deliberately not the consumer read path
    (`catalog.build_payload(include_published=True)`), which is unchanged.
    """
    from . import listing_review

    _dev(dev_slug)
    payload = catalog.build_candidate_payload(dev_slug)
    manifest_hash = listing_review.source_manifest_hash(dev_slug)
    structured = payload.get("structured") if isinstance(payload.get("structured"), dict) else {}
    corrections: dict = {}
    correction_fields = (*listing_review._STRUCTURED_DISPUTE_FIELDS,
                         *listing_review._STRUCTURED_LIST_DISPUTE_FIELDS,
                         *listing_review._STRUCTURED_RANGE_CORRECTION_FIELDS)
    for field in correction_fields:
        correction = db.get_corrected_dispute(dev_slug, field, manifest_hash)
        if not correction or correction.get("supported_value") in (None, ""):
            continue
        value = correction["supported_value"]
        if field in listing_review._STRUCTURED_RANGE_CORRECTION_FIELDS:
            low_field, high_field = listing_review._STRUCTURED_RANGE_CORRECTION_FIELDS[field]
            bounds = None
            if isinstance(value, (list, tuple)) and len(value) == 2:
                bounds = (value[0], value[1])
            elif isinstance(value, dict):
                if value.get("min") is not None and value.get("max") is not None:
                    bounds = (value["min"], value["max"])
                elif value.get(low_field) is not None and value.get(high_field) is not None:
                    bounds = (value[low_field], value[high_field])
            if bounds is None:
                continue  # a scalar count was committed as a reading
            try:
                structured[low_field] = float(bounds[0])
                structured[high_field] = float(bounds[1])
            except (TypeError, ValueError):
                continue
        elif field in listing_review._STRUCTURED_LIST_DISPUTE_FIELDS:
            items = ([part.strip() for part in value.split(",") if part.strip()]
                     if isinstance(value, str) else value)
            if not isinstance(items, (list, tuple)) or not items:
                continue
            structured[field] = [str(item).strip() for item in items if str(item).strip()]
        elif field in listing_review._STRUCTURED_DISPUTE_FIELDS:
            structured[field] = value
            if field == "delivery":
                payload.setdefault("development", {})["delivery"] = value
            if field == "zone":
                development = payload.setdefault("development", {})
                development["zone"] = value
                try:
                    from . import places
                    geo_dev = {**(_dev(dev_slug) or {}), "zone": value}
                    payload["geography"] = places.geography(geo_dev, structured)
                except Exception:  # noqa: BLE001 - geography view is derived
                    pass
        corrections[field] = {
            "value": value, "quote": correction.get("quote"),
            "document": (correction.get("evidence") or {}).get("name"),
            "fingerprint": correction.get("fingerprint"),
        }
    if corrections:
        payload["structured"] = structured
        payload["_structured_corrections"] = corrections
    payload["_source_manifest"] = [
        {
            key: doc.get(key)
            for key in ("drive_file_id", "drive_name", "doc_type", "md5",
                        "modified_time", "size_bytes", "publicly_shareable")
            if doc.get(key) is not None
        }
        for doc in (
            {**raw_doc, "doc_type": catalog.effective_document_type(dev_slug, raw_doc)}
            for raw_doc in db.get_documents(dev_slug)
        )
        if doc.get("drive_file_id")
    ]
    return payload


def _draft_revision(draft: dict | None) -> int:
    if not isinstance(draft, dict):
        return 0
    nested = draft.get("draft")
    candidate = nested if isinstance(nested, dict) else draft
    return int(candidate.get("revision") or draft.get("revision") or 0)


def _draft_effective_payload(draft: dict | None, fallback: dict | None = None) -> dict:
    if isinstance(draft, dict):
        payload = draft.get("effective_payload")
        if isinstance(payload, dict):
            return payload
        payload = draft.get("effective")
        if isinstance(payload, dict):
            return payload
    return fallback if isinstance(fallback, dict) else {}


def _materialize_mcp_draft(dev_slug: str, *, actor: str = "admin") -> dict:
    """Freeze the current generated/overridden MCP payload as a draft revision."""
    current = db.get_publication_draft(dev_slug, "mcp")
    generated = build_mcp_generated_payload(dev_slug)
    if current and current.get("generated_payload") == generated:
        draft = current
    else:
        # generate_mcp_draft preserves the current overrides while taking a
        # fresh source snapshot. It is deliberately called before the worker
        # starts so the job can consume an immutable revision.
        draft = generate_mcp_draft(dev_slug, actor=actor)
    draft["validation"] = validate_mcp_payload(dev_slug, draft.get("effective_payload") or {})
    return draft


def _unique_blockers(blockers: list[dict]) -> list[dict]:
    result = []
    seen = set()
    for blocker in blockers:
        key = (
            blocker.get("code"), blocker.get("field"), blocker.get("message"),
        )
        if key in seen:
            continue
        seen.add(key)
        result.append(blocker)
    return result


def _publication_blockers(dev_slug: str, preflight: dict) -> list[dict]:
    """Return the MCP validation blockers that stop a publication.

    Whether the development has a live consumer item is the automatic-update
    gate (``live_consumer_items``), not a publication blocker.
    """
    return _unique_blockers(
        list(preflight.get("mcp_validation", {}).get("blockers") or [])
    )


def listing_publication_preflight(dev_slug: str, *, materialize: bool = False,
                                  actor: str = "admin") -> dict:
    """Build the local decision packet for the one-click listing action.

    With ``materialize=True`` this function creates the immutable MCP draft
    consumed by the durable worker. Without it, all values are derived in
    memory so dashboard reads remain side-effect free.
    """
    dev = _dev(dev_slug)
    current_mcp = db.get_publication_draft(dev_slug, "mcp")
    generated_mcp = build_mcp_generated_payload(dev_slug)
    mcp_draft = (
        _materialize_mcp_draft(dev_slug, actor=actor)
        if materialize else current_mcp
    )
    mcp_effective = _draft_effective_payload(mcp_draft, generated_mcp)
    mcp_validation = validate_mcp_payload(dev_slug, mcp_effective)
    preflight = {
        "dev": dev,
        "mcp_draft": mcp_draft,
        "mcp_generated": generated_mcp,
        "mcp_effective": mcp_effective,
        "mcp_validation": mcp_validation,
    }
    blockers = _publication_blockers(dev_slug, preflight)
    from . import wix_content
    source_dev = {**dev, **(
        mcp_effective.get("development")
        if isinstance(mcp_effective.get("development"), dict) else {}
    )}
    if wix_content.is_rental_listing(
            source_dev, mcp_effective.get("structured") or {}):
        blockers.append({
            "code": "rental_listing", "field": "structured.listing_type",
            "message": ("Rental listings use the separate Wix-only rental "
                        "workflow and are not published through the sale flow"),
        })
    preflight["blockers"] = _unique_blockers(blockers)
    preflight["ready"] = not preflight["blockers"]
    latest = db.get_latest_publication_revision(dev_slug, "mcp")
    preflight["flow"] = {
        "name": READ_WRITE_CHECK_FLOW,
        "version": READ_WRITE_CHECK_FLOW_VERSION,
    }
    preflight["confidence"] = (latest or {}).get("confidence")
    return preflight


def _spec_na_fields(content: dict) -> list[str]:
    """English specification rows whose verified fact is absent (value N/A)."""
    spec_rows = content.get("spec_rows") if isinstance(content, dict) else None
    if not isinstance(spec_rows, dict):
        return []
    rows = spec_rows.get("en")
    if not isinstance(rows, list):
        return []
    fields: list[str] = []
    for row in rows:
        if not isinstance(row, dict):
            continue
        if str(row.get("value") or "").strip().upper() != "N/A":
            continue
        label = str(row.get("label") or "").strip()
        if label and label not in fields:
            fields.append(label)
    return fields


def listing_confidence_report(*, level: str | None = None) -> list[dict]:
    """Read-only confidence report for every development's latest revision.

    Only revisions published by the READ -> WRITE -> CHECK flow carry a frozen
    ``confidence`` object; legacy revisions are skipped rather than reported as
    a confidence the flow never computed. Each row names the level, its
    code-computed reasons, the fields shown as N/A in the specs and the
    checker's audit items (fact suspicions). No model call, no write.
    """
    wanted = str(level).strip().lower() if level is not None else None
    report: list[dict] = []
    for dev in db.list_developments(limit=1_000_000, include_inactive=True):
        slug = dev.get("slug")
        if not slug:
            continue
        revision = db.get_latest_publication_revision(slug, "mcp")
        if not revision:
            continue
        content = revision.get("generated_content")
        if not isinstance(content, dict):
            continue
        if content.get("flow") != READ_WRITE_CHECK_FLOW:
            continue
        confidence = content.get("confidence")
        if not isinstance(confidence, dict):
            confidence = revision.get("confidence")
        if not isinstance(confidence, dict):
            confidence = {}
        level_value = str(confidence.get("level") or "unknown").lower()
        if wanted and level_value != wanted:
            continue
        row = {
            "slug": slug,
            "revision_id": revision.get("id"),
            "level": level_value,
            "reasons": list(confidence.get("reasons") or []),
            "sources_newest": confidence.get("sources_newest"),
            "availability": (
                content.get("availability")
                if content.get("availability") is not None
                else confidence.get("availability")
            ),
            "availability_confidence": (
                content.get("availability_confidence")
                or confidence.get("availability_confidence")
            ),
            "price_source": (
                content.get("price_source")
                or confidence.get("price_source")
            ),
            "price_source_document_id": content.get("price_source_document_id"),
            "price_source_as_of": content.get("price_source_as_of"),
            "na_fields": _spec_na_fields(content),
            "audit": list(content.get("audit") or []),
            "fact_status": dict(content.get("fact_status") or {}),
            "flow": READ_WRITE_CHECK_FLOW,
        }
        report.append(row)
    report.sort(key=lambda item: (item.get("level") or "", item.get("slug") or ""))
    return report


def _published_snapshot_is_current(dev_slug: str, preflight: dict) -> bool:
    mcp_draft = preflight.get("mcp_draft")
    if not mcp_draft:
        return False
    mcp_revision = _draft_revision(mcp_draft)
    mcp_publication = db.get_latest_publication_revision(dev_slug, "mcp")
    if not mcp_publication or mcp_publication.get("draft_revision") != mcp_revision:
        return False
    return mcp_draft.get("generated_payload") == preflight.get("mcp_generated")


def _casamigo_item_is_live(dev_slug: str) -> bool:
    """True when the migrated Casamigo product for this development is live.

    Casamigo's per-development identity is the local
    ``webflow_development_links`` row (``collection_kind='property_listings'``)
    that records the migrated slug. It is read from the local DB only: no
    integration configuration, HTTP call or link recovery is involved.
    """
    link = db.get_webflow_link(dev_slug, PROPERTY_COLLECTION)
    return _property_listing_has_been_published(dev_slug, link)


def live_consumer_items(dev_slug: str) -> dict:
    """Report which live consumer items exist for a development.

    Susi is the Wix Headless ``Listings`` collection; Casamigo is the Payload
    product migrated from Webflow. Both are read from the local catalog. A
    missing configuration or a stale link is simply not live — this never
    creates, publishes or repairs a consumer item.
    """
    wix_link = db.get_wix_link(dev_slug)
    wix_live = bool(
        wix_link
        and wix_link.get("link_state") == "linked"
        and wix_service.is_listing_target(wix_link)
    )
    return {"wix": wix_live, "casamigo": _casamigo_item_is_live(dev_slug)}


# A durable publication for either consumer is one job, so both consumers report
# `processing` while it is queued or running.
CONSUMER_JOB_TYPES = {LISTING_PUBLICATION_JOB, AUTOMATIC_LISTING_UPDATE_JOB}


def consumer_states(dev_slug: str, *, active_jobs: list[dict] | None = None) -> dict:
    """Report the publication state of each consumer for one development.

    Webflow is retired, so it no longer has a state of its own: ``wix_state`` and
    ``casamigo_state`` replace the single ``webflow_state``. There is no separate
    draft or publication ledger per consumer — the link row is the record — so
    the possible values are:

    * ``processing`` — a durable publication for this development is queued or
      running;
    * ``live`` — the consumer serves the item (Wix link ``linked`` at the
      ``Listings`` target, or a published Casamigo product);
    * ``draft`` — the Wix link points at the ``Listings`` target but the remote
      item is still an unpublished draft;
    * ``retired`` — a Wix link exists but names an item the site no longer
      renders (the retired Editor ``Recipes`` collection) or a listing retired in
      place. Reported honestly instead of as ``absent``, which would invite a
      second automatic create;
    * ``absent`` — no link at all. Casamigo only has ``live`` and ``absent``.
    """
    jobs = active_jobs if active_jobs is not None else [
        job for job in db.list_jobs(dev_slug=dev_slug, limit=50)
        if job.get("status") in {"queued", "running"}
    ]
    if any(job.get("job_type") in CONSUMER_JOB_TYPES for job in jobs):
        return {"wix_state": "processing", "casamigo_state": "processing"}
    live = live_consumer_items(dev_slug)
    wix_link = db.get_wix_link(dev_slug)
    if live["wix"]:
        wix_state = "live"
    elif wix_service.is_listing_target(wix_link) and wix_link.get("link_state") == "draft":
        wix_state = "draft"
    elif wix_link:
        wix_state = "retired"
    else:
        wix_state = "absent"
    return {
        "wix_state": wix_state,
        "casamigo_state": "live" if live["casamigo"] else "absent",
    }


def _consumer_states_by_dev() -> dict[str, list[dict]]:
    """Group every queued/running job by development, in two queries.

    Rendering one page of Operations would otherwise issue a per-development job
    read, and the summary renders every development.
    """
    grouped: dict[str, list[dict]] = {}
    for status in ("queued", "running"):
        for job in db.list_jobs(status=status, limit=100000):
            dev_slug = job.get("dev_slug")
            if dev_slug:
                grouped.setdefault(dev_slug, []).append(job)
    return grouped


def _with_consumer_states(rows: list[dict], active: dict[str, list[dict]] | None = None) -> list[dict]:
    """Attach ``wix_state``/``casamigo_state`` to pipeline rows, computed on read.

    The projection table has no wix/casamigo columns and adding them would be a
    schema migration, so the states are derived from the catalog each time they
    are read rather than persisted.
    """
    grouped = _consumer_states_by_dev() if active is None else active
    for row in rows:
        row.update(consumer_states(
            row.get("dev_slug"), active_jobs=grouped.get(row.get("dev_slug"), []),
        ))
    return rows


def _property_listing_has_been_published(dev_slug: str, link: dict | None = None) -> bool:
    """Return whether the migrated Property Listing is a live, operator-approved item.

    New staged items are linked before their first publication so the pipeline
    can resume safely. They must not be auto-published just because a later
    source scan happens to touch the development. A publication revision is
    the strongest signal; legacy reviewed links are treated as live unless
    they were created by the staged pipeline and have never been published.
    """
    if db.get_latest_publication_revision(dev_slug, "webflow"):
        return True
    link = link or db.get_webflow_link(dev_slug, PROPERTY_COLLECTION)
    if not link or link.get("link_state") not in REVIEWED_LINK_STATES:
        return False
    return link.get("match_method") not in {
        "property_pipeline_create", "property_pipeline_update",
    }


def _publication_action(dev_slug: str, preflight: dict | None = None) -> dict:
    preflight = preflight or listing_publication_preflight(dev_slug)
    active = db.get_active_job(LISTING_PUBLICATION_JOB, dev_slug)
    if active:
        progress = db._decode_json(active.get("progress_json")) or {}
        return {
            "state": "publishing", "label": "Publishing...", "issue_count": 0,
            "job_id": active.get("id"), "stage": active.get("stage") or progress.get("stage"),
            "review_section": None, "issues": [],
        }
    automatic = db.get_active_job(AUTOMATIC_LISTING_UPDATE_JOB, dev_slug)
    if automatic:
        progress = db._decode_json(automatic.get("progress_json")) or {}
        return {
            "state": "publishing", "label": "Updating automatically...", "issue_count": 0,
            "job_id": automatic.get("id"), "stage": automatic.get("stage") or progress.get("stage"),
            "review_section": None, "issues": [], "automatic": True,
        }

    # Any live consumer item means automatic updates apply to this development;
    # the migrated Casamigo link and the Wix `Listings` link are both consumers.
    already_live = any(live_consumer_items(dev_slug).values())
    if _published_snapshot_is_current(dev_slug, preflight):
        return {
            "state": "published", "label": "Published", "issue_count": 0,
            "job_id": None, "stage": None, "review_section": None, "issues": [],
            "automatic": bool(already_live),
        }

    blockers = preflight.get("blockers") or []
    if blockers:
        section = "readiness"
        if already_live:
            return {
                "state": "auto_blocked",
                "label": "Auto-update paused",
                "issue_count": len(blockers), "job_id": None, "stage": None,
                "review_section": section, "issues": blockers, "automatic": True,
            }
        return {
            "state": "review_required",
            "label": f"Review {len(blockers)} issue{'s' if len(blockers) != 1 else ''}",
            "issue_count": len(blockers), "job_id": None, "stage": None,
            "review_section": section, "issues": blockers,
        }

    jobs = db.list_jobs(dev_slug=dev_slug, limit=100)
    latest = next(
        (job for job in jobs if job.get("job_type") == LISTING_PUBLICATION_JOB),
        None,
    )
    latest_automatic = next(
        (job for job in jobs if job.get("job_type") == AUTOMATIC_LISTING_UPDATE_JOB),
        None,
    )
    if latest_automatic and latest_automatic.get("status") == "failed":
        return {
            "state": "failed", "label": "Retry automatic update", "issue_count": 0,
            "job_id": latest_automatic.get("id"), "stage": latest_automatic.get("stage"),
            "review_section": "retry", "issues": [], "automatic": True,
        }
    if latest_automatic and latest_automatic.get("status") == "review_required":
        progress = db._decode_json(latest_automatic.get("progress_json")) or {}
        return {
            "state": "auto_blocked", "label": "Auto-update paused",
            "issue_count": max(1, len(progress.get("blockers") or [])),
            "job_id": latest_automatic.get("id"), "stage": latest_automatic.get("stage"),
            "review_section": progress.get("review_section") or "readiness",
            "issues": progress.get("blockers") or [], "automatic": True,
        }
    if latest and latest.get("status") == "review_required":
        progress = db._decode_json(latest.get("progress_json")) or {}
        open_cases = db.list_review_cases(status="open", dev_slug=dev_slug, limit=100)
        case_id = progress.get("review_case_id")
        if not case_id or any(case.get("id") == case_id for case in open_cases):
            section = progress.get("review_section") or "matches"
            return {
                "state": "review_required",
                "label": "Review matches" if section == "matches" else "Review issues",
                "issue_count": max(1, len(progress.get("blockers") or [])),
                "job_id": latest.get("id"), "stage": latest.get("stage"),
                "review_section": section, "issues": progress.get("blockers") or [],
            }
    if latest and latest.get("status") == "failed":
        return {
            "state": "failed", "label": "Retry publication", "issue_count": 0,
            "job_id": latest.get("id"), "stage": latest.get("stage"),
            "review_section": "retry", "issues": [],
        }

    if already_live:
        return {
            "state": "auto_sync", "label": "Auto-updates enabled", "issue_count": 0,
            "job_id": None, "stage": None, "review_section": None, "issues": [],
            "automatic": True,
        }
    return {
        "state": "ready", "label": "Publish listing",
        "issue_count": 0, "job_id": None, "stage": None, "review_section": None,
        "issues": [],
    }


def _operator_issue_count(action: dict) -> int:
    """Count distinct operator fixes rather than internal validation echoes.

    Validation correctly repeats a missing map point as missing latitude,
    longitude, and MCP readiness. Those are useful diagnostics in the full
    record, but they are one human task in the quick-win queue.
    """
    codes = {
        str(item.get("code") or "")
        for item in (action.get("issues") or [])
        if item.get("code")
    }
    if not codes:
        return 0
    location_codes = {"location_required", "latitude_required", "longitude_required"}
    count = len(codes - {"mcp_not_ready"})
    if codes.intersection(location_codes):
        count -= max(0, len(codes.intersection(location_codes)) - 1)
    # mcp_not_ready is a downstream signal for another concrete field. Keep a
    # conservative single review task if it is ever returned on its own.
    return max(1, count)


def _source_snapshot(dev: dict) -> tuple[str, dict, dict | None, dict | None]:
    scan = db.get_drive_scan_state(dev["slug"]) or {}
    mapping = db.get_current_drive_mapping(dev["slug"])
    memberships = [row for row in db.list_source_memberships(
        source_kind=SOURCE_KIND, limit=10000,
    ) if row.get("mapped_dev_slug") == dev["slug"]]
    membership = next(
        iter(sorted(
            memberships,
            key=lambda row: {"absent": 0, "changed": 1}.get(row.get("status"), 2),
        )),
        None,
    )
    health = scan.get("source_health") or "never_scanned"
    if health in {"partial", "unreachable", "transient_error", "empty"}:
        # The scanner retains the underlying health/error details. Operations
        # intentionally exposes one safe public failure state.
        state = "unavailable"
    elif membership and membership.get("status") == "absent":
        # A source disappearing from the authoritative index is not a reason
        # to delete local data. Keep the last known good snapshot frozen until
        # an operator remaps or restores the source.
        state = "unavailable"
    elif not scan.get("last_success_at"):
        state = "not_observed"
    elif membership and membership.get("status") == "changed":
        state = "changes_available"
    elif dev.get("data_state") == "current":
        state = "up_to_date"
    else:
        state = "changes_available"
    return state, scan, mapping, membership


def _image_counts(dev_slug: str) -> dict:
    docs = db.get_documents(dev_slug)
    discovered = 0
    usable = 0
    for doc in docs:
        mime = doc.get("mime_type") or ""
        if not mime.startswith("image") and not str(doc.get("local_path") or "").lower().endswith(
            (".jpg", ".jpeg", ".png", ".webp")
        ):
            continue
        discovered += 1
        if (doc.get("local_path") and Path(doc["local_path"]).exists()
                and catalog.is_marketing_image(doc)):
            usable += 1
    return {"discovered": discovered, "usable": usable}


def _is_image_document(doc: dict) -> bool:
    mime = str(doc.get("mime_type") or "").lower()
    path = str(doc.get("local_path") or "").lower()
    return mime.startswith("image") or path.endswith(_IMAGE_SUFFIXES)


def _url_path(value) -> str:
    try:
        return urlparse(str(value or "")).path
    except (TypeError, ValueError):
        return str(value or "")


def _gallery_key(item: dict) -> tuple[str, str]:
    return _url_path(item.get("url")), str(item.get("name") or "")


def _image_candidate_data(dev_slug: str) -> list[dict]:
    """Return source-backed gallery candidates without exposing local paths."""
    generated = build_mcp_generated_payload(dev_slug)
    current = db.get_publication_draft(dev_slug, "mcp")
    effective = (current or {}).get("effective_payload") or generated
    current_gallery = effective.get("gallery") or []
    generated_gallery = generated.get("gallery") or []
    current_by_key = {
        _gallery_key(item): (index, item)
        for index, item in enumerate(current_gallery)
    }
    generated_by_key = {
        _gallery_key(item): (index, item)
        for index, item in enumerate(generated_gallery)
    }
    recommended_keys = set(generated_by_key)

    candidates = []
    for source_order, doc in enumerate(db.get_documents(dev_slug)):
        if not _is_image_document(doc):
            continue
        path = str(doc.get("local_path") or "")
        lower_path = path.lower()
        url = links.make_document_url(path) if path else ""
        key = _gallery_key({"url": url, "name": doc.get("drive_name")})
        current_match = current_by_key.get(key)
        generated_match = generated_by_key.get(key)
        reason = None
        if not path or not Path(path).is_file():
            reason = "Image is not available locally"
        elif doc.get("doc_type") in _DOCUMENT_TYPES or (
                doc.get("doc_type") == "other" and lower_path.endswith(".pdf")):
            reason = f"Classified as a {doc.get('doc_type') or 'document'} document"
        elif lower_path.endswith(_VIDEO_SUFFIXES):
            reason = "Video files are not marketing images"
        elif doc.get("is_real_estate") == 0:
            reason = "Classifier rejected this as non-real-estate imagery"
        elif doc.get("fresh_tag") == "construction":
            reason = "Construction-progress imagery is not in the marketing gallery"

        selected_item = current_match[1] if current_match else None
        generated_item = generated_match[1] if generated_match else None
        assessment = catalog.classifier.gallery_image_assessment({
            "name": doc.get("drive_name"),
            "path": doc.get("drive_path"),
            "caption": (
                selected_item["caption"] if selected_item and "caption" in selected_item
                else doc.get("caption")
            ),
            "category": (
                selected_item["category"] if selected_item and "category" in selected_item
                else doc.get("caption_category")
            ),
        })
        candidates.append({
            "id": str(doc.get("drive_file_id") or ""),
            "name": doc.get("drive_name") or Path(path).name,
            "url": url,
            "caption": (
                selected_item["caption"] if selected_item and "caption" in selected_item
                else doc.get("caption")
            ),
            "category": (
                selected_item["category"] if selected_item and "category" in selected_item
                else doc.get("caption_category")
            ),
            "usable": reason is None,
            "rejection_reason": reason,
            "selected": bool(selected_item) and reason is None,
            "recommended": key in recommended_keys and reason is None,
            "recommendation_rank": generated_match[0] + 1 if generated_match and reason is None else None,
            "recommendation_reason": assessment.get("reason") if reason is None else None,
            "_selected_order": current_match[0] if current_match and reason is None else None,
            "_source_order": source_order,
            "_generated_order": generated_match[0] if generated_item else None,
        })
    candidates.sort(key=lambda item: (
        0 if item["selected"] else 1,
        item["_selected_order"] if item["selected"]
        else item["_generated_order"] if item["_generated_order"] is not None
        else item["_source_order"],
    ))
    selected_seen = False
    for item in candidates:
        item["primary"] = bool(item["selected"] and not selected_seen)
        selected_seen = selected_seen or item["selected"]
    return candidates


def get_mcp_image_review(dev_slug: str) -> dict:
    candidates = _image_candidate_data(dev_slug)
    public = [{key: value for key, value in item.items() if not key.startswith("_")}
              for item in candidates]
    return {
        "images": public,
        "selected_count": sum(1 for item in public if item["selected"]),
        "usable_count": sum(1 for item in public if item["usable"]),
        "discovered_count": len(public),
        "recommended_count": sum(1 for item in public if item.get("recommended")),
        "selection_method": "vision_caption_scene_diversity",
    }


def _has_extracted_value(value) -> bool:
    if value is None:
        return False
    if isinstance(value, str):
        return bool(value.strip()) and value.strip() not in {"null", "None"}
    return bool(value)


def _public_extraction_job(job: dict | None) -> dict | None:
    if not job:
        return None
    return {
        "id": job.get("id"),
        "status": job.get("status"),
        "stage": job.get("stage"),
        "created_at": job.get("created_at"),
        "updated_at": job.get("updated_at"),
        "progress": db._decode_json(job.get("progress_json")) or {},
    }


def document_review(dev_slug: str) -> dict:
    """Return source documents with editable category and extraction context."""
    _dev(dev_slug)
    documents = []
    for doc in db.get_documents(dev_slug):
        extraction = extract_info.get_extraction(dev_slug, doc.get("drive_file_id"))
        data = (extraction or {}).get("data") or {}
        stored_type = doc.get("doc_type") or "other"
        effective_type = catalog.effective_document_type(dev_slug, doc)
        file_id = str(doc.get("drive_file_id") or "")
        local_path = doc.get("local_path")
        has_text = bool(doc.get("text_path") and Path(doc["text_path"]).is_file())
        has_local_file = bool(local_path and Path(local_path).is_file())
        extraction_status = (
            "complete" if extraction
            else "not_applicable" if effective_type not in extract_info.EXTRACT_TYPES
            else "not_run" if has_text or has_local_file
            else "unavailable"
        )
        documents.append({
            "drive_file_id": file_id,
            "drive_name": doc.get("drive_name") or file_id,
            "drive_path": doc.get("drive_path") or "Root",
            "mime_type": doc.get("mime_type"),
            "size_bytes": doc.get("size_bytes"),
            "modified_time": doc.get("modified_time"),
            "doc_type": stored_type,
            "effective_type": effective_type,
            "doc_type_override": doc.get("doc_type_override"),
            "publicly_shareable": bool(doc.get("publicly_shareable", 1)),
            "category_source": (
                "manual" if doc.get("doc_type_override")
                else "detected" if effective_type != stored_type
                else "catalog"
            ),
            "extraction_type": (extraction or {}).get("doc_type"),
            "has_extraction": bool(extraction),
            "extraction_status": extraction_status,
            "extraction_model": (extraction or {}).get("model"),
            "extraction_created_at": (extraction or {}).get("created_at"),
            "extracted_fields": sorted(
                key for key, value in data.items()
                if key not in {"confidence", "no_price_range", "no_financing_plan", "vision_tried"}
                and _has_extracted_value(value)
            ),
            "has_text": has_text,
            "has_local_file": has_local_file,
            "file_url": (
                f"/api/ops/developments/{quote(dev_slug, safe='')}/documents/"
                f"{quote(file_id, safe='')}/file"
                if file_id and has_local_file else None
            ),
            "signals": {
                "has_price_range": _has_extracted_value(data.get("price_range")),
                "has_financing_plan": _has_extracted_value(data.get("financing_plan")),
            },
        })
    documents.sort(key=lambda item: (item["doc_type"], item["drive_name"].lower()))
    extraction_job = _public_extraction_job(db.get_active_job("extract", dev_slug))
    return {
        "documents": documents,
        "category_options": [
            {
                "value": value,
                "label": catalog.DOC_TYPE_LABELS.get(
                    value, value.replace("_", " ").title(),
                ),
            }
            for value in config.DOC_TYPES
        ],
        "counts": {
            "documents": len(documents),
            "manual_overrides": sum(bool(item["doc_type_override"]) for item in documents),
            "detected_mismatches": sum(
                item["effective_type"] != item["doc_type"] for item in documents
            ),
            "needs_extraction": sum(
                item["extraction_status"] == "not_run" for item in documents
            ),
        },
        "extraction_job": extraction_job,
    }


def set_document_categories(dev_slug: str, changes: list[dict], *, actor: str = "admin") -> dict:
    """Persist reviewed document categories and refresh the MCP draft."""
    dev = _dev(dev_slug)
    if not isinstance(changes, list) or not changes:
        raise ValueError("at least one document category change is required")

    current = {
        str(doc.get("drive_file_id")): doc
        for doc in db.get_documents(dev_slug)
        if doc.get("drive_file_id")
    }
    normalized = []
    event_changes = []
    for change in changes:
        if not isinstance(change, dict):
            raise ValueError("each document category change must be an object")
        file_id = str(change.get("drive_file_id") or "").strip()
        doc_type = str(change.get("doc_type") or "").strip()
        document = current.get(file_id)
        if not document:
            raise ValueError(f"document not found: {file_id or 'missing id'}")
        if doc_type not in config.DOC_TYPES:
            raise ValueError(f"invalid document type: {doc_type!r}")
        normalized.append({"drive_file_id": file_id, "doc_type": doc_type})
        event_changes.append({
            "drive_file_id": file_id,
            "drive_name": document.get("drive_name"),
            "previous_type": document.get("doc_type"),
            "new_type": doc_type,
        })

    updated = db.set_document_type_overrides(dev_slug, normalized)
    db.record_change_event(
        "document_category_changed", "info", "operations",
        f"Document categories updated for {dev.get('name') or dev_slug}",
        dev_slug=dev_slug, details={"actor": actor, "changes": event_changes},
    )
    draft = generate_mcp_draft(dev_slug, actor=actor)
    review = document_review(dev_slug)
    return {"documents": review["documents"], "category_options": review["category_options"],
            "counts": review["counts"], "updated": updated, "draft": draft}


def set_document_public_visibility(dev_slug: str, drive_file_id: str, *,
                                   publicly_shareable: bool,
                                   actor: str = "admin") -> dict:
    """Hide or restore one source file in public catalog/listing payloads."""
    dev = _dev(dev_slug)
    document = db.get_document_by_drive_id(dev_slug, drive_file_id)
    if not document:
        raise ValueError(f"document not found: {drive_file_id or 'missing id'}")
    if not isinstance(publicly_shareable, bool):
        raise ValueError("publicly_shareable must be a boolean")
    db.set_document_public_visibility(dev_slug, drive_file_id, publicly_shareable)
    db.record_change_event(
        "document_public_visibility_changed", "info", "operations",
        f"Public document visibility updated for {dev.get('name') or dev_slug}",
        dev_slug=dev_slug,
        details={"actor": actor, "drive_file_id": drive_file_id,
                 "drive_name": document.get("drive_name"),
                 "publicly_shareable": publicly_shareable},
    )
    draft = generate_mcp_draft(dev_slug, actor=actor)
    return {"document": db.get_document_by_drive_id(dev_slug, drive_file_id), "draft": draft}


def queue_extraction(dev_slug: str, *, actor: str = "admin") -> dict:
    """Queue a full, explicit extraction pass without publishing anything."""
    _dev(dev_slug)
    active = db.get_active_job("extract", dev_slug)
    if active:
        return {"status": "already_active", "job": _public_extraction_job(active)}

    job = job_service.enqueue(
        "extract", dev_slug, requested_by=actor,
        progress={
            "force_price": True,
            "force_full": True,
            "requested_from": "operations_document_review",
        },
        idempotency_key=f"extract:{dev_slug}:force",
    )
    db.record_change_event(
        "extraction_requested", "info", "operations",
        f"Forced document extraction queued for {dev_slug}",
        dev_slug=dev_slug,
        details={
            "actor": actor,
            "force_price": True,
            "force_full": True,
            "job_id": job.get("id"),
        },
        dedupe_key=f"extraction_requested:{dev_slug}:{job.get('id')}",
    )
    rebuild_pipeline_state(dev_slug)
    return {"status": "queued", "job": _public_extraction_job(job)}


# Phrases with which a document says it does not describe this development. A
# listing whose only description is one of these has no description.
_DESCRIPTION_GAPS = (
    "no matching project", "does not identify a development",
    "no specific development", "not mentioned in the source",
    "specific details are not available", "the supplied source does not",
    "not identified in the source", "no information about this development",
)


def description_gap(description: str) -> str | None:
    """The phrase showing a description is not about this development, or None."""
    folded = " ".join(description.casefold().split())
    for phrase in _DESCRIPTION_GAPS:
        if phrase in folded:
            return f'the description contains "{phrase}"'
    return None


# A sale price below these is almost always a misread (a parking space, a
# deposit, a per-m² figure, USD labelled MXN), and a range wider than this
# usually mixes products or currencies. Neither is rejected: publication waits
# for a person, and the price already live stays live until then.
_SALE_PRICE_FLOOR = {"USD": 40_000, "MXN": 700_000}
_MAX_PRICE_SPREAD = 6


def implausible_price(parsed: dict, currency: str, listing_type: str | None = None) -> str | None:
    """Why a parsed price range should be confirmed by a person, or None."""
    low = parsed.get("min")
    if low is None:
        return None
    low = float(low)
    high = float(parsed.get("max") or low)
    rental = "rent" in str(listing_type or "").casefold()
    floor = _SALE_PRICE_FLOOR.get(str(currency or "").upper())
    if not rental and floor and low < floor:
        return f"starts at {low:,.0f} {currency.upper()}, below a plausible sale price"
    if low > 0 and high / low > _MAX_PRICE_SPREAD:
        return f"top of the range is {high / low:.0f}x the bottom"
    return None


def validate_mcp_payload(dev_slug: str, payload: dict, *,
                         source_state: str | None = None) -> dict:
    dev = _dev(dev_slug)
    structured = payload.get("structured") or {}
    development = payload.get("development") or {}
    blockers = []
    warnings = []

    def blocker(code: str, field: str, message: str):
        blockers.append({"code": code, "field": field, "message": message})

    if not str(development.get("location") or dev.get("location") or "").strip():
        blocker("city_required", "development.location", "City is required")
    has_location = _has_confirmed_location(dev)
    if not has_location:
        # A map point is one optional fact with a designed empty state, not a
        # precondition. Blocking publication on it is why the last mile needed a
        # human for every listing instead of only the ambiguous ones
        # (docs/listing-content-architecture.md §5.9). The page renders without a
        # map; a wrong pin would be worse than none.
        warnings.append({
            "code": "location_optional", "field": "development.location_coordinates",
            "message": "No confirmed map point; the listing publishes without a map",
        })
    if not str(development.get("zone") or dev.get("zone") or "").strip():
        blocker("region_required", "development.zone", "Region is required")
    # Price policy: no amount is a designed empty state (price on request), not
    # a blocker.  A payload whose own price fields are null/absent never falls
    # back to the older catalog/development price in the database.
    if "price_range" in structured:
        price = structured.get("price_range")
    elif "price_range" in development:
        price = development.get("price_range")
    else:
        price = dev.get("price_range")
    price_text = str(price or "").strip()
    if not price_text or price_text.casefold() in {
            "price on request", "precio a consultar"}:
        # No stated price is a designed empty state, not a defect: the listing
        # publishes as price on request (owner decision, 2026-12-08). A stated
        # but unreadable or implausible amount still needs review.
        warnings.append({
            "code": "price_on_request", "field": "structured.price_range",
            "message": "No price stated; the listing publishes as price on request",
        })
    else:
        # The price gate reads the typed price fact, not a second parse of the
        # string: `facts` already decided whether the currency is evidence-backed
        # (`stated_in_text`/`model`) or only a parser default, and whether the
        # amount has a basis. A default currency is `currency_unknown` here.
        price_fact = facts.build_price_fact(
            price_text,
            currency=structured.get("currency") or development.get("currency"),
            currency_evidence=structured.get("currency_source"),
            listing_type=structured.get("listing_type") or dev.get("listing_type"),
            source=structured.get("currency_source"),
        )
        if price_fact.status in {"unparsed", "currency_unknown", "basis_unknown"}:
            blocker("price_required", "structured.price_range",
                    "A meaningful price with currency is required")
        elif price_fact.status == "stated":
            reason = implausible_price(
                price_fact.as_dict(), price_fact.currency or "",
                structured.get("listing_type") or dev.get("listing_type"),
            )
            if reason:
                blocker("price_review", "structured.price_range",
                        f"The price needs a person to confirm it before publication: {reason}")
    description = structured.get("description") or development.get("summary") or dev.get("summary")
    if not str(description or "").strip():
        blocker("description_required", "structured.description", "A meaningful description is required")
    else:
        gap = description_gap(str(description))
        if gap:
            # The extraction said so itself. `galia` went live with "No Matching
            # Project in Source Data … a portfolio of … Amaranto" as its summary:
            # a true reading of a contractor's CV used as the listing's copy.
            blocker("description_review", "structured.description",
                    f"The description is not about this development: {gap}")
    gallery = payload.get("gallery") or []
    if len(gallery) < 5:
        blocker("images_required", "gallery", f"At least 5 usable marketing images are required; {len(gallery)} selected")
    if source_state is None:
        source_state, scan, mapping, _ = _source_snapshot(dev)
    else:
        _, scan, mapping, _ = _source_snapshot(dev)
    if not mapping or mapping.get("mapping_state") != "verified" or mapping.get("folder_kind") != "development_root":
        blocker("mapping_required", "source.mapping", "A verified development-root mapping is required")
    if source_state != "up_to_date":
        blocker("source_snapshot_required", "source", f"Current complete source snapshot required; source is {source_state}")
    if scan.get("source_health") != "healthy":
        blocker("source_unavailable", "source.health", "Mapped Drive source is not healthy")
    if dev.get("data_state") != "current":
        blocker("local_data_stale", "data_state", "Local MCP data is not current")
    fatal = [case for case in db.list_review_cases(status="open", dev_slug=dev_slug, limit=100)
             if case.get("case_type") in FATAL_REVIEW_CASES and case.get("severity") == "high"]
    for case in fatal:
        blocker("review_required", "review", case.get("summary") or "Fatal review case is open")
    if not structured.get("unit_types"):
        warnings.append({"code": "unit_types_missing", "field": "structured.unit_types", "message": "Bedrooms/unit types are optional"})
    if payload.get("size_m2_min") is None and payload.get("size_m2_max") is None:
        warnings.append({"code": "size_missing", "field": "size_m2", "message": "Square meters are optional"})
    return {
        "valid": not blockers,
        "blockers": blockers,
        "warnings": warnings,
        "checks": {
            "city": not any(item["code"] == "city_required" for item in blockers),
            "location": has_location and not any(
                item["code"] == "city_required" for item in blockers
            ),
            "region": not any(item["code"] == "region_required" for item in blockers),
            "price": not any(item["code"] == "price_required" for item in blockers),
            "description": not any(item["code"] == "description_required" for item in blockers),
            "images": len(gallery) >= 5,
            "source": source_state == "up_to_date",
        },
    }


def _mcp_provenance(generated: dict, overrides: dict) -> dict:
    result = {}
    for section, value in generated.items():
        if isinstance(value, dict):
            result[section] = {
                key: "manual_override" if key in (overrides.get(section) or {}) else "generated"
                for key in value
            }
        else:
            result[section] = "manual_override" if section in overrides else "generated"
    return result


def get_mcp_draft(dev_slug: str) -> dict:
    _dev(dev_slug)
    draft = db.get_publication_draft(dev_slug, "mcp")
    if not draft:
        generated = build_mcp_generated_payload(dev_slug)
        validation_result = validate_mcp_payload(dev_slug, generated)
        return {
            "draft": None, "generated_payload": generated,
            "effective_payload": generated, "overrides": {},
            "validation": validation_result,
            "provenance": _mcp_provenance(generated, {}),
        }
    draft["validation"] = validate_mcp_payload(
        dev_slug, draft.get("effective_payload") or {},
    )
    draft["provenance"] = _mcp_provenance(draft["generated_payload"], draft["overrides"])
    return draft


def generate_mcp_draft(dev_slug: str, *, actor: str = "admin",
                       expected_revision: int | None = None) -> dict:
    current = db.get_publication_draft(dev_slug, "mcp")
    generated = build_mcp_generated_payload(dev_slug)
    overrides = (current or {}).get("overrides") or {}
    effective = _sanitize(_merge(generated, overrides))
    validation_result = validate_mcp_payload(dev_slug, effective)
    draft = db.save_publication_draft(
        dev_slug, "mcp", generated_payload=generated, overrides=overrides,
        effective_payload=effective, validation_result=validation_result,
        content_hash=content_hash(effective),
        status="ready" if validation_result["valid"] else "draft",
        expected_revision=expected_revision, base_revision=(current or {}).get("revision"),
        actor=actor,
    )
    db.record_change_event(
        "mcp_draft_saved", "info", "operations", f"MCP draft saved for {dev_slug}",
        dev_slug=dev_slug, details={"revision": draft["revision"]},
        dedupe_key=f"mcp_draft:{dev_slug}:{draft['revision']}",
    )
    rebuild_pipeline_state(dev_slug)
    draft["provenance"] = _mcp_provenance(generated, overrides)
    return draft


def save_mcp_draft(dev_slug: str, *, revision: int, overrides: dict,
                   actor: str = "admin") -> dict:
    current = db.get_publication_draft(dev_slug, "mcp")
    if not current:
        if revision != 0:
            raise db.RevisionConflict(0)
        current = {"revision": 0, "generated_payload": build_mcp_generated_payload(dev_slug), "overrides": {}}
    if int(revision) != int(current.get("revision") or 0):
        raise db.RevisionConflict(int(current.get("revision") or 0))
    generated = current["generated_payload"]
    overrides = _sanitize(overrides or {})
    effective = _sanitize(_merge(generated, overrides))
    validation_result = validate_mcp_payload(dev_slug, effective)
    draft = db.save_publication_draft(
        dev_slug, "mcp", generated_payload=generated, overrides=overrides,
        effective_payload=effective, validation_result=validation_result,
        content_hash=content_hash(effective),
        status="ready" if validation_result["valid"] else "draft",
        expected_revision=revision, base_revision=revision, actor=actor,
    )
    db.record_change_event(
        "mcp_draft_saved", "info", "operations", f"MCP draft edited for {dev_slug}",
        dev_slug=dev_slug, details={"revision": draft["revision"], "previous_revision": revision},
        dedupe_key=f"mcp_draft:{dev_slug}:{draft['revision']}",
    )
    rebuild_pipeline_state(dev_slug)
    draft["provenance"] = _mcp_provenance(generated, overrides)
    return draft


def save_mcp_gallery(dev_slug: str, *, revision: int, images: list,
                     actor: str = "admin") -> dict:
    """Persist a source-backed gallery selection as an MCP draft override."""
    if not isinstance(images, list):
        raise ValueError("images must be a list")
    if len(images) > 10:
        raise ValueError("no more than 10 marketing images may be selected")

    candidates = _image_candidate_data(dev_slug)
    by_id = {item["id"]: item for item in candidates if item["id"]}
    selected = []
    seen = set()
    for image in images:
        if not isinstance(image, dict):
            raise ValueError("each image selection must be an object")
        image_id = str(image.get("id") or "").strip()
        candidate = by_id.get(image_id)
        if not candidate:
            raise ValueError(f"unknown source image: {image_id or 'missing id'}")
        if not candidate["usable"]:
            raise ValueError(f"image is not eligible: {candidate['rejection_reason']}")
        if image_id in seen:
            raise ValueError(f"duplicate source image: {image_id}")
        seen.add(image_id)
        caption = candidate.get("caption")
        if "caption" in image:
            caption = str(image.get("caption") or "").strip()
        selected.append({
            "name": candidate["name"],
            "url": candidate["url"],
            "caption": caption[:240] if isinstance(caption, str) else None,
            "category": candidate.get("category"),
        })

    current = db.get_publication_draft(dev_slug, "mcp")
    overrides = copy.deepcopy((current or {}).get("overrides") or {})
    overrides["gallery"] = selected
    draft = save_mcp_draft(
        dev_slug, revision=revision, overrides=overrides, actor=actor,
    )
    return {"draft": draft, "images": get_mcp_image_review(dev_slug)}


def _published_revision(dev_slug: str, target: str) -> int | None:
    row = db.get_latest_publication_revision(dev_slug, target)
    return row.get("draft_revision") if row else None


def _state_for_dev(dev: dict) -> dict:
    slug = dev["slug"]
    source_state, scan, mapping, membership = _source_snapshot(dev)
    image_counts = _image_counts(slug)
    preflight = listing_publication_preflight(slug)
    mcp_generated = preflight["mcp_generated"]
    mcp_draft = preflight["mcp_draft"]
    mcp_payload = preflight["mcp_effective"]
    mcp_validation = validate_mcp_payload(slug, mcp_payload, source_state=source_state)
    mcp_published = _published_revision(slug, "mcp")
    active_jobs = [job for job in db.list_jobs(dev_slug=slug, limit=50)
                   if job.get("status") in {"queued", "running"}]
    active_job = active_jobs[0] if active_jobs else None
    mcp_link = db.get_webflow_link(slug, MCP_COLLECTION)
    # A verified MCP link is the durable record that this development already
    # has an item in the migrated MCP collection. The publication_revisions
    # table was added later, so legacy items can have no local revision row at
    # all. Treating those rows as blocked made Operations hide every existing
    # MCP listing after the projection was introduced.
    if mcp_link and mcp_link.get("link_state") in REVIEWED_LINK_STATES:
        mcp_state = "published"
    elif not db.get_documents(slug):
        mcp_state = "absent"
    elif (
        mcp_published and mcp_draft
        and mcp_published == _draft_revision(mcp_draft)
        and mcp_draft.get("generated_payload") == mcp_generated
    ):
        mcp_state = "published"
    elif mcp_validation["valid"]:
        mcp_state = "ready"
    else:
        mcp_state = "blocked"
    events_count = db.count_change_events(dev_slug=slug, event_types=SOURCE_EVENTS)
    latest_event = db.get_latest_change_event(dev_slug=slug)
    last_change = (latest_event or {}).get("occurred_at") or dev.get("updated_at")
    publication_action = _publication_action(slug, preflight)
    return {
        "city": dev.get("location") or dev.get("zone"),
        "source_state": source_state,
        "source_last_seen_at": (membership or {}).get("last_seen_at") or scan.get("last_attempt_at"),
        "source_last_success_at": scan.get("last_success_at"),
        "source_changes_count": events_count,
        "usable_images_count": image_counts["usable"],
         "selected_images_count": len(mcp_payload.get("gallery") or []),
        "discovered_images_count": image_counts["discovered"],
        "mcp_blocker_count": len(mcp_validation.get("blockers") or []),
        "mcp_warning_count": len(mcp_validation.get("warnings") or []),
        "mcp_state": mcp_state,
        "mcp_draft_revision": (mcp_draft or {}).get("revision"),
        "mcp_published_revision": mcp_published,
        "active_job_id": active_job.get("id") if active_job else None,
        "publication_action": publication_action,
        "publication_issue_count": _operator_issue_count(publication_action),
        "last_significant_change_at": last_change,
    }


def rebuild_pipeline_state(dev_slug: str | None = None) -> int:
    devs = [_dev(dev_slug)] if dev_slug else db.list_developments(limit=100000)
    for dev in devs:
        db.upsert_pipeline_state(dev["slug"], _state_for_dev(dev))
    return len(devs)


def _stale_projection_slugs(conn) -> list[str]:
    """Return developments whose inputs changed after their state projection."""
    rows = conn.execute(
        """WITH input_updates AS (
                 SELECT slug, updated_at FROM developments
                 UNION ALL
                 SELECT dev_slug, updated_at FROM drive_scan_state
                 UNION ALL
                 SELECT dev_slug, updated_at
                   FROM development_drive_mappings
                  WHERE is_current = 1
                 UNION ALL
                 SELECT mapped_dev_slug, last_seen_at
                   FROM source_memberships
                  WHERE mapped_dev_slug IS NOT NULL
                 UNION ALL
                 SELECT dev_slug, updated_at
                   FROM catalog_review_cases
                  WHERE dev_slug IS NOT NULL AND status = 'open'
                 UNION ALL
                 SELECT dev_slug, updated_at FROM publication_drafts
                 UNION ALL
                 SELECT dev_slug, updated_at
                   FROM pipeline_jobs
                  WHERE dev_slug IS NOT NULL
             )
             SELECT DISTINCT input_updates.slug
               FROM input_updates
               LEFT JOIN development_pipeline_state state
                 ON state.dev_slug = input_updates.slug
              WHERE state.dev_slug IS NULL
                 OR (input_updates.updated_at IS NOT NULL
                 AND state.updated_at IS NOT NULL
                 AND input_updates.updated_at > state.updated_at)"""
    ).fetchall()
    return [row[0] for row in rows if row[0]]


_INIT_LOCK = threading.Lock()


def initialize() -> None:
    """Initialize the additive projection once for the application process."""
    # Single-flight: every /operations request calls this, so without a lock a
    # stale projection turns each concurrent request into its own full
    # rebuild of all developments, saturating the worker thread pool.
    with _INIT_LOCK:
        _initialize_locked()


def _initialize_locked() -> None:
    config.ensure_dirs()
    db.init_db()
    conn = db.get_conn()
    have = conn.execute("SELECT COUNT(*) FROM development_pipeline_state").fetchone()[0]
    total = conn.execute("SELECT COUNT(*) FROM developments").fetchone()[0]
    missing_publication_actions = conn.execute(
        "SELECT 1 FROM development_pipeline_state "
        "WHERE publication_action IS NULL OR publication_issue_count < 0 LIMIT 1"
    ).fetchone()
    if have < total or missing_publication_actions:
        rebuild_pipeline_state()
    else:
        # Consumer state is computed from the link tables on read, so drift is
        # probed there rather than from a persisted state column (W3b removed the
        # last consumer column from the projection).
        projection_drift = conn.execute(
            """SELECT 1
                 FROM development_pipeline_state s
                JOIN developments d ON d.slug = s.dev_slug
               WHERE s.source_state IN ('partial', 'frozen')
                  OR (s.mcp_state='ready'
                 AND (d.gmaps_lat IS NULL OR d.gmaps_lng IS NULL))
                  OR (s.mcp_state='published'
                 AND (d.gmaps_lat IS NULL OR d.gmaps_lng IS NULL)
                 AND NOT EXISTS (
                     SELECT 1 FROM webflow_development_links l
                      WHERE l.dev_slug=s.dev_slug
                        AND l.collection_kind=?
                        AND l.link_state IN ('verified', 'sync_error')
                 ))
              LIMIT 1""",
             (MCP_COLLECTION,),
        ).fetchone()
        if projection_drift:
            rebuild_pipeline_state()
        else:
            for dev_slug in _stale_projection_slugs(conn):
                rebuild_pipeline_state(dev_slug)


def get_state(dev_slug: str) -> dict:
    dev = _dev(dev_slug)
    state = db.get_pipeline_state(dev_slug)
    fresh = _state_for_dev(dev)
    if not state or any(state.get(key) != value for key, value in fresh.items()):
        state = db.upsert_pipeline_state(dev_slug, fresh)
    # The consumer states are derived from the link tables on read; the
    # projection table has no wix/casamigo columns and adding them would be a
    # schema migration.
    return {**(state or fresh), **_with_consumer_states([{
        "dev_slug": dev_slug,
    }])[0]}


def get_location(dev_slug: str) -> dict:
    dev = _dev(dev_slug)
    return {
        "city": dev.get("location"),
        "zone": dev.get("zone"),
        "latitude": dev.get("gmaps_lat"),
        "longitude": dev.get("gmaps_lng"),
        "address": dev.get("gmaps_formatted_address"),
        "updated_at": dev.get("gmaps_updated_at"),
    }


def save_location(dev_slug: str, latitude, longitude, address: str | None = None,
                  *, actor: str = "admin") -> dict:
    """Save an operator-confirmed map point and refresh the local projection."""
    _dev(dev_slug)
    try:
        latitude = float(latitude)
        longitude = float(longitude)
    except (TypeError, ValueError) as exc:
        raise ValueError("Latitude and longitude must be numbers") from exc
    if not -90 <= latitude <= 90:
        raise ValueError("Latitude must be between -90 and 90")
    if not -180 <= longitude <= 180:
        raise ValueError("Longitude must be between -180 and 180")
    if address is not None:
        address = str(address).strip() or None
        if address and len(address) > 500:
            raise ValueError("The confirmed address is limited to 500 characters")
    db.set_development_gmaps(dev_slug, latitude, longitude, address)
    db.record_change_event(
        "location_saved", "info", "operations", f"Location confirmed for {dev_slug}",
        dev_slug=dev_slug, details={"latitude": latitude, "longitude": longitude},
        dedupe_key=f"location_saved:{dev_slug}:{latitude}:{longitude}",
    )
    rebuild_pipeline_state(dev_slug)
    return {"location": get_location(dev_slug), "state": get_state(dev_slug)}


def save_source_fact_overrides(dev_slug: str, facts: dict, *, source_label: str,
                               source_quote: str, actor: str = "admin") -> dict:
    """Record explicit owner/operator facts without destroying document evidence."""
    _dev(dev_slug)
    if not isinstance(facts, dict) or not facts:
        raise ValueError("at least one fact override is required")
    numeric_fields = {
        "size_m2_min", "size_m2_max", "lot_area_m2_min", "lot_area_m2_max",
        "bedrooms_min", "bedrooms_max", "bathrooms", "garage_spaces",
    }
    unknown = set(facts) - numeric_fields
    if unknown:
        raise ValueError(f"unsupported source fact(s): {', '.join(sorted(unknown))}")
    normalized = {}
    for field, value in facts.items():
        if isinstance(value, bool):
            raise ValueError(f"{field} must be a number")
        try:
            number = float(value)
        except (TypeError, ValueError) as exc:
            raise ValueError(f"{field} must be a number") from exc
        if field in {"bedrooms_min", "bedrooms_max", "garage_spaces"}:
            if not number.is_integer() or not 0 <= number <= 20:
                raise ValueError(f"{field} must be a whole number between 0 and 20")
            normalized[field] = int(number)
        elif field == "bathrooms":
            if not 0 < number <= 30 or round(number * 2) != number * 2:
                raise ValueError("bathrooms must be a positive number in half-bath increments")
            normalized[field] = int(number) if number.is_integer() else number
        else:
            if not 0 < number <= 100_000:
                raise ValueError(f"{field} must be between 0 and 100000 m²")
            normalized[field] = number
    for lo, hi in (("size_m2_min", "size_m2_max"),
                   ("lot_area_m2_min", "lot_area_m2_max"),
                   ("bedrooms_min", "bedrooms_max")):
        if lo in normalized and hi in normalized and normalized[lo] > normalized[hi]:
            raise ValueError(f"{lo} cannot exceed {hi}")
    overrides = db.save_development_fact_overrides(
        dev_slug, normalized, source_label=source_label,
        source_quote=source_quote, actor=actor,
    )
    db.record_change_event(
        "source_fact_override_saved", "info", "operations",
        f"Owner/operator fact overrides saved for {_dev(dev_slug).get('name') or dev_slug}",
        dev_slug=dev_slug,
        details={"actor": actor, "fields": sorted(normalized), "source_label": source_label},
    )
    structured = catalog._build_structured(dev_slug, db.get_documents(dev_slug))
    rebuild_pipeline_state(dev_slug)
    return {"fact_overrides": overrides, "structured": structured}


def list_development_states(**filters) -> dict:
    # Consumer state is computed on read, so its filters cannot be SQL clauses.
    # They are applied to every hydrated row *before* paging, so `total` and the
    # page boundaries describe the filtered set.
    consumer_filters = {
        key: filters.pop(key) for key in ("wix_state", "casamigo_state")
        if filters.get(key)
    }

    def select(rows: list[dict]) -> list[dict]:
        return _filter_consumer_rows(_with_consumer_states(rows), consumer_filters)

    missing_field = filters.get("missing_field")
    if missing_field and missing_field != "any":
        allowed = {
            "city": {"city_required"},
            # A missing map point no longer blocks publication, so it is offered
            # as an optional enrichment rather than a "missing field".
            "location": {"location_optional"},
            "region": {"region_required"},
            "price": {"price_required"},
            "description": {"description_required"},
            "images": {"images_required"},
            "source": {
                "mapping_required", "source_snapshot_required", "source_unavailable",
                "local_data_stale", "review_required",
            },
        }
        if missing_field not in allowed:
            raise ValueError(f"unsupported missing field: {missing_field}")
        requested_page = max(1, int(filters.get("page", 1)))
        requested_size = max(1, min(int(filters.get("page_size", 50)), 100))
        query_filters = {key: value for key, value in filters.items()
                         if key not in {"missing_field", "page", "page_size"}}
        query_filters.update(page=1, page_size=100)
        all_rows = []
        while True:
            batch = db.list_pipeline_states(**query_filters)
            all_rows.extend(batch["rows"])
            if len(all_rows) >= batch["total"] or not batch["rows"]:
                break
            query_filters["page"] += 1
        matching = []
        for row in all_rows:
            try:
                validation_result = validate_mcp_payload(
                    row["dev_slug"], build_mcp_generated_payload(row["dev_slug"]),
                )
            except (KeyError, ValueError):
                continue
            codes = {item.get("code") for item in validation_result.get("blockers", [])}
            # A field can also be reported as a warning: a missing map point is
            # optional, so it is an enrichment the operator may still want to do
            # rather than a reason the listing cannot publish.
            codes |= {item.get("code")
                      for item in validation_result.get("warnings", [])
                      if str(item.get("code") or "").endswith("_optional")}
            if codes.intersection(allowed[missing_field]):
                matching.append(row)
        matching = select(matching)
        start = (requested_page - 1) * requested_size
        return {
            "total": len(matching), "page": requested_page, "page_size": requested_size,
            "rows": matching[start:start + requested_size],
        }
    if not consumer_filters:
        result = db.list_pipeline_states(**filters)
        result["rows"] = _with_consumer_states(result["rows"])
        return result
    query_filters = {
        key: value for key, value in filters.items()
        if key not in {"page", "page_size"}
    }
    query_filters.update(page=1, page_size=100)
    all_rows = []
    while True:
        batch = db.list_pipeline_states(**query_filters)
        all_rows.extend(batch["rows"])
        if len(all_rows) >= batch["total"] or not batch["rows"]:
            break
        query_filters["page"] += 1
    matching = select(all_rows)
    requested_page = max(1, int(filters.get("page", 1)))
    requested_size = max(1, min(int(filters.get("page_size", 50)), 100))
    start = (requested_page - 1) * requested_size
    return {
        "total": len(matching), "page": requested_page, "page_size": requested_size,
        "rows": matching[start:start + requested_size],
    }


def _filter_consumer_rows(rows: list[dict], filters: dict) -> list[dict]:
    """Apply the wix_state/casamigo_state filters to hydrated rows."""
    if not filters:
        return rows
    return [
        row for row in rows
        if all(row.get(key) == value for key, value in filters.items())
    ]


def summary() -> dict:
    initialize()
    rows = db.list_pipeline_states(page=1, page_size=100)
    all_rows = rows["rows"]
    # The catalog is currently small enough for summary counts; the table API
    # itself remains paginated and does not hydrate payloads.
    page = 2
    while len(all_rows) < rows["total"]:
        batch = db.list_pipeline_states(page=page, page_size=100)["rows"]
        if not batch:
            break
        all_rows.extend(batch)
        page += 1
    _with_consumer_states(all_rows)
    scanner = db.get_active_scanner_run() or (db.list_scanner_runs(limit=1) or [None])[0]
    jobs = db.list_jobs(limit=1000)
    counts = {
        "new_upstream": len(db.list_source_memberships(source_kind=SOURCE_KIND, status="new_upstream", limit=10000)),
        "source_changes": sum(1 for row in all_rows if row.get("source_state") == "changes_available"),
        "ready_to_publish": sum(
            1 for row in all_rows
            if (row.get("publication_action") or {}).get("state") == "ready"
        ),
        "needs_mcp": sum(1 for row in all_rows if row.get("mcp_state") == "blocked"),
        "mcp_ready": sum(1 for row in all_rows if row.get("mcp_state") == "ready"),
        "wix_live": sum(1 for row in all_rows if row.get("wix_state") == "live"),
        "casamigo_live": sum(1 for row in all_rows if row.get("casamigo_state") == "live"),
        "active_jobs": sum(1 for job in jobs if job.get("status") in {"queued", "running"}),
        "failed_jobs": sum(1 for job in jobs if job.get("status") == "failed"),
        "quick_fixes": sum(
            1 for row in all_rows
            if (row.get("publication_action") or {}).get("state") == "review_required"
            and not (row.get("publication_action") or {}).get("automatic")
            and int(row.get("publication_issue_count") or 0) == 1
        ),
        "needs_attention": sum(
            1 for row in all_rows
            if (
                (row.get("publication_action") or {}).get("state") == "auto_blocked"
                or (
                    (row.get("publication_action") or {}).get("state") == "review_required"
                    and not (row.get("publication_action") or {}).get("automatic")
                    and int(row.get("publication_issue_count") or 0) > 1
                )
            )
        ),
    }
    return {"counts": counts, "scanner": scanner, "developments": len(all_rows),
            "source_health": {
                "last_success": max((row.get("source_last_success_at") or "" for row in all_rows), default="") or None,
                "states": _counts(all_rows, "source_state"),
            },
            "mcp_states": _counts(all_rows, "mcp_state"),
            "wix_states": _counts(all_rows, "wix_state"),
            "casamigo_states": _counts(all_rows, "casamigo_state"),
            "wix_pacing": db.automatic_wix_pacing(),
            "funnel": _funnel_safe()}


def _funnel_safe() -> dict | None:
    """The funnel, or None if it cannot be computed.

    Monitoring must never take the Operations overview down: the funnel is the
    best description of where the pipeline stands, and a failure inside it is a
    reason to show no funnel, not a reason to hide every other count.
    """
    try:
        from . import pipeline_funnel
        return {**pipeline_funnel.funnel(),
                "monotonic_problems": pipeline_funnel.monotonic_problems()}
    except Exception:
        log.exception("pipeline funnel unavailable")
        return None


def _counts(rows: list[dict], key: str) -> dict:
    result = {}
    for row in rows:
        value = row.get(key) or "unknown"
        result[value] = result.get(value, 0) + 1
    return result


def request_scanner_run(*, actor: str = "admin") -> dict:
    run = db.create_scanner_run("manual", requested_by=actor)
    if not run.get("already_active"):
        db.record_change_event(
            "scanner_requested", "info", "operations", "Manual scanner run queued",
            run_id=run["id"], details={"requested_by": actor},
            dedupe_key=f"scanner_requested:{run['id']}",
        )
    return run


def scanner_run_detail(run_id: int) -> dict:
    run = db.get_scanner_run(run_id)
    if not run:
        raise ValueError(f"unknown scanner run: {run_id}")
    run["targets"] = db.list_scanner_targets(run_id)
    return run


def source_inbox() -> list[dict]:
    return db.list_source_memberships(source_kind=SOURCE_KIND, status="new_upstream", limit=10000)


def add_source_membership(source_key: str, *, actor: str = "admin") -> dict:
    membership = next((row for row in db.list_source_memberships(source_kind=SOURCE_KIND, limit=10000)
                       if row["source_key"] == source_key), None)
    if not membership:
        raise ValueError(f"unknown BaseTotal source: {source_key}")
    if membership.get("mapped_dev_slug"):
        return {"status": "already_mapped", "development": db.get_development(membership["mapped_dev_slug"])}
    name = membership.get("observed_name") or source_key
    folder_id = membership.get("folder_id")
    if not folder_id:
        raise ValueError("source does not include a Drive folder id")
    result = development_service.create_candidate(
        name, f"https://drive.google.com/drive/folders/{folder_id}", actor=actor,
    )
    db.upsert_source_membership(
        SOURCE_KIND, source_key, mapped_dev_slug=result["development"]["slug"], status="mapped",
    )
    db.record_change_event(
        "source_development_added", "info", "operations", f"Added {name} to MCP",
        dev_slug=result["development"]["slug"], details={"source_key": source_key},
        dedupe_key=f"source_added:{source_key}",
    )
    rebuild_pipeline_state(result["development"]["slug"])
    return result


def map_source_membership(source_key: str, dev_slug: str, *, actor: str = "admin") -> dict:
    dev = _dev(dev_slug)
    membership = next((row for row in db.list_source_memberships(source_kind=SOURCE_KIND, limit=10000)
                       if row["source_key"] == source_key), None)
    if not membership:
        raise ValueError(f"unknown BaseTotal source: {source_key}")
    if not membership.get("folder_id"):
        raise ValueError("source does not include a Drive folder id")
    existing = db.find_current_mapping_by_folder(membership["folder_id"], exclude_slug=dev_slug)
    if existing:
        raise ValueError("source folder is already verified for another development")
    mapping = db.add_drive_mapping(
        dev_slug, membership["folder_id"],
        f"https://drive.google.com/drive/folders/{membership['folder_id']}",
        folder_name=membership.get("observed_name"), mapping_state="proposed",
        folder_kind="unknown", source=SOURCE_KIND,
    )
    db.upsert_source_membership(
        SOURCE_KIND, source_key, mapped_dev_slug=dev_slug, status="mapped",
    )
    return {"membership": membership, "development": dev, "mapping": mapping}


def ignore_source_membership(source_key: str, *, reason: str, actor: str = "admin") -> dict:
    if not reason or len(reason.strip()) < 3:
        raise ValueError("an ignore reason is required")
    membership = next((row for row in db.list_source_memberships(source_kind=SOURCE_KIND, limit=10000)
                       if row["source_key"] == source_key), None)
    if not membership:
        raise ValueError(f"unknown BaseTotal source: {source_key}")
    db.set_source_suppression(SOURCE_KIND, source_key, reason, created_by=actor)
    updated = db.upsert_source_membership(
        SOURCE_KIND, source_key, status="ignored",
    )
    return {"membership": updated, "reason": reason}


def jobs(*, status: str | None = None, dev_slug: str | None = None,
         after_event_id: int = 0) -> list[dict]:
    result = []
    for job in db.list_jobs(status=status, dev_slug=dev_slug, limit=1000):
        events = db.get_job_events(job["id"], after_event_id=after_event_id, limit=1)
        if after_event_id and not events:
            continue
        job["progress"] = db._decode_json(job.pop("progress_json", None))
        job["latest_event"] = events[-1] if events else None
        result.append(job)
    return result


def job_detail(job_id: int) -> dict:
    job = db.get_job(job_id)
    if not job:
        raise ValueError(f"unknown job: {job_id}")
    job["progress"] = db._decode_json(job.pop("progress_json", None))
    job["events"] = db.get_job_events(job_id, limit=500)
    return job


def retry_job(job_id: int) -> dict:
    if not db.retry_job(job_id):
        raise ValueError("only failed jobs can be retried")
    return job_detail(job_id)


# ── The one approval boundary (§3c S8) ─────────────────────────────────────
#
# Legacy listing-review authorization boundary. Since owner decision 2026-12-18
# no publication or automatic path calls this: the publication worker runs
# READ -> WRITE -> CHECK directly and keeps identity/policy hard gates in
# preflight. Retained so older callers and module tests keep working.

def assert_publishable(dev_slug: str, payload: dict, *, actor: str | None = None,
                       allow_incomplete_review: bool = False,
                       override_reason: str | None = None,
                       decision_input_hash: str | None = None) -> dict:
    """Read the stored review that authorizes a payload; return what to publish.

    The identity check is against the **unmodified** candidate: the payload the
    review was taken of, which is the hash the decision is stored under. An
    `approve_with_omissions` does not block because the candidate still carries
    an omitted value — an omission is part of the authorisation. The returned
    `effective_payload` is the candidate minus the fields the decision omits,
    and that is what every publication path writes.

    `decision_input_hash` is for a caller that holds an already-approved
    revision (the freshness path republishes the revision's own payload): the
    recorded identity selects the decision, and the payload is then required to
    carry nothing further the decision omits.

    Returns ``{"input_hash", "decision", "override_reason", "effective_payload",
    "omitted_fields"}`` for the caller to store on the revision. Raises
    `PublicationReviewBlocked` when there is no decision, when it is a refusal,
    when an unoverridden `needs_evidence` blocks, when the decision names a field
    the payload cannot locate, or when a payload presented under a recorded
    identity still carries a value that identity omits.
    """
    from . import listing_review

    supplied_identity = str(decision_input_hash or "").strip() or None
    input_hash = supplied_identity
    if not input_hash:
        packet = listing_review.build_packet(dev_slug, payload=payload)
        input_hash = packet["input_hash"]
    reason = str(override_reason or "").strip()
    override = bool(allow_incomplete_review) and bool(reason)
    stored = db.get_listing_review_decision(
        dev_slug, input_hash, listing_review.REVIEW_VERSION,
    )
    if not stored:
        if not override:
            raise PublicationReviewBlocked(
                dev_slug, decision=None, input_hash=input_hash,
                reason="no listing review decision exists for the current input",
            )
        return {"input_hash": input_hash, "decision": "operator_override",
                "override_reason": reason, "effective_payload": payload,
                "omitted_fields": []}

    decision = str(stored.get("decision") or "")
    decision_payload = stored.get("payload") or {}
    if decision == "refuse":
        raise PublicationReviewBlocked(
            dev_slug, decision=decision, input_hash=input_hash,
            reason=str(decision_payload.get("reason") or "the listing was refused"),
        )
    if decision == "needs_evidence":
        if not override:
            raise PublicationReviewBlocked(
                dev_slug, decision=decision, input_hash=input_hash,
                reason=str(decision_payload.get("reason")
                           or "the review requires more evidence"),
            )
        return {"input_hash": input_hash, "decision": decision,
                "override_reason": reason, "effective_payload": payload,
                "omitted_fields": []}
    if decision in {"approve", "approve_with_omissions"}:
        try:
            effective, removed = listing_review.apply_omissions(
                payload, decision_payload,
                # A payload read from an approved revision was reduced by this
                # same decision: its omitted names no longer have an address,
                # which is the outcome we want, not an unresolvable one.
                replay=supplied_identity is not None,
            )
        except listing_review.ReviewError as exc:
            raise PublicationReviewBlocked(
                dev_slug, decision=decision, input_hash=input_hash,
                reason=str(exc),
            ) from exc
        if supplied_identity and removed:
            # The revision was approved without these values already. Carrying
            # one now means the approved payload is no longer the one that was
            # authorised.
            raise PublicationReviewBlocked(
                dev_slug, decision=decision, input_hash=input_hash,
                reason=("the approved payload still carries "
                        + ", ".join(removed)
                        + " which its review omitted"),
            )
        return {"input_hash": input_hash, "decision": decision,
                "override_reason": None, "effective_payload": effective,
                "omitted_fields": removed}
    raise PublicationReviewBlocked(
        dev_slug, decision=decision or None, input_hash=input_hash,
        reason=f"unknown review decision {decision!r}",
    )


def _omitted_fields_present(payload: dict, decision_payload: dict) -> list[str]:
    """Fields the review omitted that the payload still carries with a value.

    Read-only measurement for reports and tests; publication applies the
    omission with `listing_review.apply_omissions` instead of refusing.
    """
    from . import listing_review

    fields = decision_payload.get("fields") if isinstance(decision_payload, dict) else None
    if not isinstance(fields, list):
        return []
    structured = payload.get("structured") if isinstance(payload, dict) else None
    if not isinstance(structured, dict):
        structured = {}
    containers = [structured, payload if isinstance(payload, dict) else {}]
    present: list[str] = []
    for item in fields:
        if not isinstance(item, dict) or str(item.get("action") or "") != "omit":
            continue
        name = listing_review._canonical_field_name(item.get("name"))
        if not name:
            continue
        for container in containers:
            if name in container and container.get(name) not in (None, "", [], {}):
                if name not in present:
                    present.append(name)
                break
    return present


def _listing_review_decision_fields(dev_slug: str,
                                    input_hash: str | None) -> dict:
    """The fields and evidence requests behind a stored review decision.

    Read from the decision the boundary consulted, so a reported block quotes the
    reviewer rather than recomputing what it might have meant.
    """
    from . import listing_review

    if not input_hash:
        return {"fields": [], "evidence_requests": []}
    stored = db.get_listing_review_decision(
        dev_slug, input_hash, listing_review.REVIEW_VERSION,
    )
    payload = (stored or {}).get("payload") or {}
    if not isinstance(payload, dict):
        return {"fields": [], "evidence_requests": []}
    fields = []
    for item in payload.get("fields") or []:
        if not isinstance(item, dict):
            continue
        fields.append({
            "name": item.get("name"),
            "action": item.get("action"),
            "scope": item.get("scope"),
            "reason_code": item.get("reason_code"),
        })
    requests = [str(item) for item in payload.get("evidence_requests") or []
                if str(item).strip()]
    return {"fields": fields, "evidence_requests": requests}


def _record_listing_review_block(dev_slug: str, *, decision: str | None,
                                 reason: str, input_hash: str | None,
                                 fields: list[dict] | None = None,
                                 evidence_requests: list[str] | None = None,
                                 repeated: bool = False,
                                 actor: str = "scanner") -> dict:
    """Record a durable, operator-visible stop for a review that did not approve.

    A `refuse`, an unmet `needs_evidence`, or an omission the payload still
    carries is an evidence problem, not a missing step: the automation stops and
    says why, with the exact fields the reviewer decided about. It never
    overrides the decision and never queues another review of the same candidate.
    """
    if fields is None or evidence_requests is None:
        stored = _listing_review_decision_fields(dev_slug, input_hash)
        fields = stored["fields"] if fields is None else fields
        evidence_requests = (stored["evidence_requests"]
                             if evidence_requests is None else evidence_requests)
    names = sorted({str(item.get("name")) for item in fields if item.get("name")})
    label = decision or "no_review"
    summary = f"{dev_slug}: listing update blocked by the {label} review"
    if names:
        summary += " (" + ", ".join(names) + ")"
    if repeated:
        summary += (" — the automatic review of this candidate did not clear the"
                    " block")
    summary += f": {reason}"
    identity = input_hash or "no-input"
    case = db.open_review_case(
        LISTING_REVIEW_BLOCKED_CASE, "high", summary, dev_slug=dev_slug,
        evidence={
            "decision": decision, "reason": reason, "input_hash": input_hash,
            "fields": fields, "evidence_requests": evidence_requests,
            "repeated": bool(repeated), "actor": actor,
        },
        dedupe_key=f"{LISTING_REVIEW_BLOCKED_CASE}:{dev_slug}:{identity}",
    )
    db.record_change_event(
        "listing_review_blocked", "warning", "operations", summary,
        dev_slug=dev_slug,
        details={
            "decision": decision, "reason": reason, "input_hash": input_hash,
            "fields": names, "evidence_requests": evidence_requests,
            "review_case_id": case.get("id"),
        },
        dedupe_key=f"listing_review_blocked:{dev_slug}:{identity}",
    )
    return {
        "status": "review_blocked", "dev_slug": dev_slug, "decision": decision,
        "reason": reason, "input_hash": input_hash, "fields": names,
        "evidence_requests": evidence_requests, "review_case_id": case.get("id"),
        "repeated": bool(repeated),
    }


def queue_automatic_listing_review(dev_slug: str, *, input_hash: str | None,
                                   reason: str, actor: str = "scanner") -> dict:
    """Queue the one automatic review a blocked source change is allowed.

    A missing decision is a missing pipeline step, not an evidence problem: the
    review is queued so the chain continues without a human. The job's idempotency
    key is the review input hash, so the same candidate is reviewed automatically
    at most once; if that review did not unblock the update, the second attempt
    records the block and stops instead of asking again. A queued/running review
    for this development wins (mutual exclusion), never a second job.
    """
    identity = input_hash or "no-input"
    key = f"{AUTOMATIC_LISTING_REVIEW_IDEMPOTENCY_PREFIX}{dev_slug}:{identity}"
    prior = db.get_job_by_idempotency_key(key)
    if prior:
        if prior.get("status") in {"queued", "running"}:
            return {
                "status": "review_queued", "dev_slug": dev_slug, "job": prior,
                "input_hash": input_hash, "already_active": True, "reason": reason,
            }
        return _record_listing_review_block(
            dev_slug, decision=None, input_hash=input_hash,
            reason=("an automatic review already ran for this candidate and did "
                    f"not authorize it: {reason}"),
            repeated=True, actor=actor,
        )
    active = db.get_active_job(LISTING_REVIEW_JOB, dev_slug)
    if active:
        return {
            "status": "review_queued", "dev_slug": dev_slug, "job": active,
            "input_hash": input_hash, "already_active": True, "reason": reason,
        }
    job = job_service.enqueue(
        LISTING_REVIEW_JOB, dev_slug, requested_by=actor,
        progress={
            "workflow": LISTING_PUBLICATION_WORKFLOW,
            "trigger": "automatic_update_blocked",
            "reason": "no_review_decision",
            "review_input_hash": input_hash,
            "automatic": True,
            "stage": "queued",
        },
        idempotency_key=key,
    )
    db.record_change_event(
        "listing_review_queued", "info", "operations",
        f"Automatic listing review queued for {dev_slug}", dev_slug=dev_slug,
        job_id=job.get("id"),
        details={"trigger": "automatic_update_blocked", "input_hash": input_hash},
        dedupe_key=f"listing_review_queued:{dev_slug}:{identity}",
    )
    return {
        "status": "review_queued", "dev_slug": dev_slug, "job": job,
        "input_hash": input_hash, "already_active": False, "reason": reason,
    }


def resume_automatic_after_review(dev_slug: str, *, decision: str | None,
                                  input_hash: str | None = None,
                                  reason: str | None = None,
                                  fields: list[dict] | None = None,
                                  evidence_requests: list[str] | None = None,
                                  actor: str = "listing-review") -> dict:
    """Hand a stored review decision back to the delivery it governs (§3f S12).

    An approving decision re-drives the publication for the development so the
    chain continues from evidence to delivery without an operator step —
    including a non-rental listing with no live consumer item (owner decision
    2026-12-15). That automatic first publication still waits for the copy gate
    and refuses an open fact dispute; a Wix delivery hold still holds it.
    Rentals keep the first-publication gate because they use separate workflow.
    `needs_evidence` and `refuse` never publish; they record a durable blocked
    state carrying the reviewer's reason and the exact fields at issue.
    """
    label = str(decision or "")
    if label not in LISTING_REVIEW_APPROVALS:
        return _record_listing_review_block(
            dev_slug, decision=label or None, input_hash=input_hash,
            reason=str(reason or "").strip()
            or "the review did not approve the listing",
            fields=fields, evidence_requests=evidence_requests, actor=actor,
        )
    return queue_automatic_listing_update(
        dev_slug, actor=actor, resume_after_review=True,
    )


def queue_automatic_listing_update(dev_slug: str, *, actor: str = "scanner",
                                   resume_after_review: bool = False) -> dict:
    """Queue the source-driven publication for a development.

    A source change refreshes MCP and the consumer items the approved revision
    is owed. A development with a live consumer item runs the automatic update
    job; a non-rental development with no live consumer item runs the
    publication job automatically (owner decision 2026-12-18). Neither path asks
    for a review decision or hands off to a review job: the publication worker
    runs READ -> WRITE -> CHECK directly, honouring the preflight hard gates,
    the delivery hold and a consumer's existing item state. Rentals keep the
    first-publication gate because they use their separate workflow.

    `resume_after_review` is retained for callers of the retired review
    handoff; it only skips the unchanged-draft check it used to relax.
    """
    dev = _dev(dev_slug)
    consumers = live_consumer_items(dev_slug)
    no_live_consumer = not any(consumers.values())
    if not db.get_documents(dev_slug):
        return {"status": "blocked", "dev_slug": dev_slug, "reason": "no ingested MCP documents"}

    existing = db.get_active_job(AUTOMATIC_LISTING_UPDATE_JOB, dev_slug)
    if existing:
        return {"status": "already_active", "dev_slug": dev_slug, "job": existing}
    manual = db.get_active_job(LISTING_PUBLICATION_JOB, dev_slug)
    if manual:
        return {"status": "already_active", "dev_slug": dev_slug, "job": manual}

    # Avoid queuing a no-op when a periodic sync runs without changing the
    # generated MCP payload. Legacy links without a publication revision are
    # still eligible because the source-driven caller is the change signal.
    generated = build_mcp_generated_payload(dev_slug)
    if no_live_consumer:
        from . import wix_content

        source_dev = {**dev, **(generated.get("development") or {})}
        if wix_content.is_rental_listing(
                source_dev, generated.get("structured") or {}):
            return {
                "status": "first_publish_required", "dev_slug": dev_slug,
                "reason": "no live Susi or Casamigo item",
            }
    current_mcp_draft = db.get_publication_draft(dev_slug, "mcp")
    latest_mcp = db.get_latest_publication_revision(dev_slug, "mcp")
    # The published revision already carries this exact candidate: nothing to
    # deliver. A draft that merely holds it is not proof of delivery — a blocked
    # attempt materializes that draft — so only a resumed (approved) update skips
    # the draft check.
    if latest_mcp and latest_mcp.get("payload") == generated:
        return {"status": "unchanged", "dev_slug": dev_slug}
    if (current_mcp_draft and current_mcp_draft.get("generated_payload") == generated
            and not resume_after_review):
        return {"status": "unchanged", "dev_slug": dev_slug}

    preflight = listing_publication_preflight(dev_slug, materialize=True, actor=actor)
    if not preflight["ready"]:
        return {
            "status": "blocked", "dev_slug": dev_slug,
            "reason": "; ".join(
                item.get("message") or item.get("code") or "Review required"
                for item in preflight.get("blockers") or []
            ),
            "blockers": preflight.get("blockers") or [],
        }
    draft = preflight.get("mcp_draft")
    if not draft or not draft.get("id"):
        return {"status": "blocked", "dev_slug": dev_slug, "reason": "MCP draft could not be materialized"}
    # Owner decision 2026-12-18: the automatic path has no review decision or
    # review handoff. Publishing runs READ -> WRITE -> CHECK directly; identity
    # and policy hard gates remain in the preflight above.
    if no_live_consumer:
        # Owner decision 2026-12-18: a new non-rental identity uses the
        # operator's publication workflow automatically on a source change
        # without a review decision. The confirmation token is supplied here
        # (no prompt); hard gates and the delivery-hold rule still run.
        confirmation = f"{LISTING_PUBLICATION_CONFIRMATION_PREFIX}{dev_slug}"
        progress = {
            "workflow": LISTING_PUBLICATION_WORKFLOW,
            "confirmation": confirmation,
            "automatic_update": True,
            "automatic": True,
            "first_publication": True,
            "reason": "source_change",
            "stage": "queued",
            "full_republish": False,
            "refresh_overview": False,
            "refresh_neighborhood": False,
            "refresh_brochure": False,
            "sync_wix": True,
            "flow": READ_WRITE_CHECK_FLOW,
            "mcp_draft_id": draft["id"],
            "mcp_revision": draft["revision"],
            "mcp_content_hash": draft["content_hash"],
            "checkpoints": {},
        }
        job = job_service.enqueue(
            LISTING_PUBLICATION_JOB, dev_slug, requested_by=actor,
            progress=progress,
            idempotency_key=(
                f"{LISTING_PUBLICATION_JOB}:{dev_slug}:automatic:wix:"
                f"{draft['id']}:{draft['revision']}:{draft['content_hash']}"
            ),
        )
    else:
        confirmation = f"{AUTOMATIC_LISTING_UPDATE_CONFIRMATION_PREFIX}{dev_slug}"
        progress = {
            "workflow": LISTING_PUBLICATION_WORKFLOW,
            "confirmation": confirmation,
            "automatic_update": True,
            "reason": "source_change",
            "stage": "queued",
            "full_republish": False,
            "flow": READ_WRITE_CHECK_FLOW,
            "mcp_draft_id": draft["id"],
            "mcp_revision": draft["revision"],
            "mcp_content_hash": draft["content_hash"],
            "checkpoints": {},
        }
        job = job_service.enqueue(
            AUTOMATIC_LISTING_UPDATE_JOB, dev_slug, requested_by=actor,
            progress=progress,
            idempotency_key=(
                f"{AUTOMATIC_LISTING_UPDATE_JOB}:{dev_slug}:"
                f"{draft['id']}:{draft['revision']}:{draft['content_hash']}"
            ),
        )
    action = {
        "state": "publishing", "label": "Updating automatically...", "issue_count": 0,
        "job_id": job.get("id"), "stage": job.get("stage") or "queued",
        "review_section": None, "issues": [], "automatic": True,
    }
    db.upsert_pipeline_state(dev_slug, {
        "active_job_id": job.get("id"), "publication_action": action,
    })
    db.record_change_event(
        "listing_auto_update_queued", "info", "operations",
        f"Automatic listing update queued for {dev_slug}", dev_slug=dev_slug,
        job_id=job.get("id"), details={"reason": "source_change", "mcp_revision": draft["revision"]},
        dedupe_key=f"listing_auto_update:{dev_slug}:{draft['revision']}",
    )
    return {"status": "queued", "dev_slug": dev_slug, "job": job, "action": action}


def queue_freshness_update(dev_slug: str, *, source_revision: int,
                           freshness_state: str, actor: str = "freshness-scheduler") -> dict:
    """Queue one freshness-only republish for a live listing (S7).

    The caller has already classified the development
    (``freshness_schedule.classify``) and confirmed the only difference from the
    approved revision is freshness-derived. This queues the existing
    ``auto_update_listing`` workflow, whose ``complete_listing_publication``
    creates one new approved revision and one ``wix`` delivery obligation through
    ``create_publication_with_deliveries`` + ``dispatch_deliveries``.

    Two boundaries are enforced here:

    * a newer approved revision wins — if the revision the classification read is
      no longer the latest, the update is refused as ``superseded`` instead of
      overwriting newer facts with an older payload;
    * the revision carries the **approved** payload unchanged, so the delivery's
      copy cache key does not move and only the freshness fields (notice, price)
      can change. A freshness delta adds no fact.

    The idempotency key is deterministic per (development, source revision,
    freshness state): replaying the same decision returns the same job, and a
    moved state or a newer revision produces a new one.
    """
    from . import freshness_schedule

    _dev(dev_slug)
    latest = db.get_latest_publication_revision(dev_slug, "mcp")
    if not latest:
        return {"status": "no_revision", "dev_slug": dev_slug}
    if source_revision is not None and int(latest["id"]) != int(source_revision):
        return {"status": "superseded", "dev_slug": dev_slug,
                "reason": "a newer approved revision exists"}
    if not live_consumer_items(dev_slug).get("wix"):
        return {"status": "no_consumer", "dev_slug": dev_slug,
                "reason": "no live Wix Listings link"}
    payload = latest.get("payload")
    if not isinstance(payload, dict) or not payload:
        return {"status": "blocked", "dev_slug": dev_slug,
                "reason": "the approved MCP payload is unavailable"}

    # A freshness pass adds no fact and creates no new review step: the
    # publication worker reuses the revision's frozen READ -> WRITE -> CHECK
    # result for unchanged sources (same source fingerprint and flow version).

    key = freshness_schedule.freshness_idempotency_key(
        dev_slug, source_revision, freshness_state)
    prior = db.get_job_by_idempotency_key(key)
    if prior and prior.get("status") in {"queued", "running", "succeeded"}:
        return {"status": "already_queued", "dev_slug": dev_slug, "job": prior}
    active = db.get_active_job(AUTOMATIC_LISTING_UPDATE_JOB, dev_slug)
    if not active:
        active = db.get_active_job(LISTING_PUBLICATION_JOB, dev_slug)
    if active:
        return {"status": "already_active", "dev_slug": dev_slug, "job": active}

    validation = validate_mcp_payload(dev_slug, payload)
    if not validation.get("valid"):
        return {"status": "blocked", "dev_slug": dev_slug,
                "reason": "the approved MCP payload no longer validates"}
    draft = db.save_publication_draft(
        dev_slug, "mcp", generated_payload=payload, overrides={},
        effective_payload=payload, validation_result=validation,
        content_hash=content_hash(payload), status="ready", actor=actor,
    )
    progress = {
        "workflow": LISTING_PUBLICATION_WORKFLOW,
        "confirmation": f"{AUTOMATIC_LISTING_UPDATE_CONFIRMATION_PREFIX}{dev_slug}",
        "automatic_update": True,
        "reason": "freshness_ageing",
        "trigger": "freshness_ageing",
        "source_revision": source_revision,
        "freshness_state": freshness_state,
        "stage": "queued",
        "full_republish": False,
        "flow": READ_WRITE_CHECK_FLOW,
        "mcp_draft_id": draft["id"],
        "mcp_revision": draft["revision"],
        "mcp_content_hash": draft["content_hash"],
        "checkpoints": {},
    }
    job = job_service.enqueue(
        AUTOMATIC_LISTING_UPDATE_JOB, dev_slug, requested_by=actor,
        progress=progress, idempotency_key=key,
    )
    db.record_change_event(
        "listing_freshness_update_queued", "info", "operations",
        f"Freshness update queued for {dev_slug}", dev_slug=dev_slug,
        job_id=job.get("id"),
        details={"freshness_state": freshness_state, "source_revision": source_revision},
        dedupe_key=f"listing_freshness_update:{dev_slug}:{source_revision}:{freshness_state}",
    )
    status = "queued" if (
        str(job.get("idempotency_key") or "") == key
        and job.get("status") == "queued"
    ) else "already_active"
    return {"status": status, "dev_slug": dev_slug, "job": job}


def queue_listing_review(dev_slug: str, *, actor: str = "operator") -> dict:
    """Queue one durable evidence-backed review of a development's listing.

    The review is additive: it stores an adjudication and never publishes. A
    stored decision for the same input fingerprint is reused by the worker, so
    re-queuing an unchanged listing makes no model call.
    """
    dev = _dev(dev_slug)
    if (dev.get("lifecycle_state") or "active") != "active":
        return {
            "status": "blocked", "dev_slug": dev_slug,
            "reason": f"development is {dev.get('lifecycle_state')}",
        }
    if not db.get_documents(dev_slug):
        return {
            "status": "blocked", "dev_slug": dev_slug,
            "reason": "no ingested MCP documents to review",
        }
    existing = db.get_active_job(LISTING_REVIEW_JOB, dev_slug)
    if existing:
        return {"status": "already_active", "dev_slug": dev_slug, "job": existing}
    job = job_service.enqueue(
        LISTING_REVIEW_JOB, dev_slug, requested_by=actor,
    )
    db.record_change_event(
        "listing_review_queued", "info", "operations",
        f"Listing review queued for {dev_slug}", dev_slug=dev_slug,
        job_id=job.get("id"),
        dedupe_key=f"listing_review_queued:{dev_slug}:{job.get('id')}",
    )
    return {"status": "queued", "dev_slug": dev_slug, "job": job}


def publish_listing(dev_slug: str, *, confirmation: str | bool | None = None,
                    actor: str = "admin", full_republish: bool = False,
                    refresh_overview: bool = False,
                    refresh_neighborhood: bool = False,
                    refresh_brochure: bool = False,
                    sync_wix: bool = True,
                    allow_incomplete_review: bool = False,
                    override_reason: str | None = None) -> dict:
    """Queue the explicit MCP-to-consumer publication workflow.

    `allow_incomplete_review` and `override_reason` remain accepted for API
    compatibility with older dashboard callers; publication no longer consults a
    review decision (owner decision 2026-12-18).
    """
    _dev(dev_slug)
    if full_republish and refresh_overview:
        raise ValueError("overview-only refresh cannot be combined with full republish")
    if full_republish and refresh_neighborhood:
        raise ValueError("neighborhood-only refresh cannot be combined with full republish")
    if refresh_overview and refresh_neighborhood:
        raise ValueError("only one section can be refreshed at a time")
    if refresh_brochure and (refresh_overview or refresh_neighborhood or full_republish):
        raise ValueError("brochure formatting cannot be combined with another refresh")
    prefix = (
        BROCHURE_REFRESH_CONFIRMATION_PREFIX if refresh_brochure else
        NEIGHBORHOOD_REFRESH_CONFIRMATION_PREFIX if refresh_neighborhood else
        OVERVIEW_REFRESH_CONFIRMATION_PREFIX if refresh_overview else
        FULL_REPUBLISH_CONFIRMATION_PREFIX if full_republish else
        LISTING_PUBLICATION_CONFIRMATION_PREFIX
    )
    expected = f"{prefix}{dev_slug}"
    if confirmation != expected:
        raise ValueError("listing publication confirmation is required")

    active = db.get_active_job(LISTING_PUBLICATION_JOB, dev_slug)
    if active:
        return {
            "status": "already_active", "job": active,
            "action": _publication_action(dev_slug),
        }

    preflight = listing_publication_preflight(
        dev_slug, materialize=True, actor=actor,
    )
    if not preflight["ready"]:
        raise PublicationBlocked(dev_slug, preflight["blockers"])
    draft = preflight["mcp_draft"]
    if not draft or not draft.get("id"):
        raise ValueError("an MCP draft could not be materialized")
    progress = {
        "workflow": LISTING_PUBLICATION_WORKFLOW,
        "confirmation": confirmation,
        "stage": "queued",
        "full_republish": bool(full_republish),
        "refresh_overview": bool(refresh_overview),
        "refresh_neighborhood": bool(refresh_neighborhood),
        "refresh_brochure": bool(refresh_brochure),
        "sync_wix": bool(sync_wix),
        "flow": READ_WRITE_CHECK_FLOW,
        "mcp_draft_id": draft["id"],
        "mcp_revision": draft["revision"],
        "mcp_content_hash": draft["content_hash"],
        "checkpoints": {},
    }
    publication_mode = (
        "brochure" if refresh_brochure else
        "neighborhood" if refresh_neighborhood else
        f"overview-v{OVERVIEW_REFRESH_WRITER_VERSION}" if refresh_overview else
        "full" if full_republish else "normal"
    )
    job = job_service.enqueue(
        LISTING_PUBLICATION_JOB, dev_slug, requested_by=actor,
        progress=progress,
        idempotency_key=(
            f"{LISTING_PUBLICATION_JOB}:{dev_slug}:{publication_mode}:"
            f"{'wix' if sync_wix else 'no-wix'}:"
            f"{draft['id']}:{draft['revision']}:{draft['content_hash']}"
        ),
    )
    action = {
        "state": "publishing", "label": "Publishing...", "issue_count": 0,
        "job_id": job.get("id"), "stage": job.get("stage") or "queued",
        "review_section": None,
    }
    # Persist the immediate queued state so the inventory reflects the click
    # before the worker claims the job and refreshes the full projection.
    db.upsert_pipeline_state(
        dev_slug, {"active_job_id": job.get("id"), "publication_action": action},
    )
    return {
        "status": "queued" if job.get("status") == "queued" else "already_active",
        "job": job,
        "action": action,
        "mcp_draft": {
            "id": draft["id"], "revision": draft["revision"],
            "content_hash": draft["content_hash"],
        },
    }


def _publication_job_with_progress(job: dict, progress: dict) -> dict:
    current = dict(job)
    current["progress_json"] = json.dumps(progress, sort_keys=True)
    return current


def _publication_checkpoint(job: dict, progress: dict, stage: str,
                            message: str) -> dict:
    progress["stage"] = stage
    progress.setdefault("checkpoints", {})[stage] = _now()
    job_service.update(
        job["id"], stage=stage, progress=progress, message=message,
    )
    return progress


def _publication_review(dev_slug: str, job: dict, progress: dict, summary: str,
                        *, section: str, case_type: str,
                        evidence: dict | list | None = None,
                        blockers: list[dict] | None = None) -> None:
    identity = progress.get("mcp_content_hash") or "snapshot"
    case = db.open_review_case(
        case_type, "high", summary, dev_slug=dev_slug, evidence=evidence,
        dedupe_key=f"{case_type}:{dev_slug}:{identity}:{job.get('id')}",
    )
    progress["review_case_id"] = case["id"]
    progress["review_section"] = section
    if blockers:
        progress["blockers"] = blockers
    raise PublicationReviewRequired(
        summary, progress=progress, review_case=case,
    )


def complete_listing_publication(job: dict) -> dict:
    """Run the checkpointed one-click publication workflow in a worker."""
    dev_slug = job.get("dev_slug")
    if not dev_slug:
        raise ValueError("publish_listing requires a development")
    progress = db._decode_json(job.get("progress_json")) or {}
    mcp_draft_id = progress.get("mcp_draft_id")
    mcp_revision = progress.get("mcp_revision")
    mcp_content_hash = progress.get("mcp_content_hash")
    mcp_draft = db.get_publication_draft(
        dev_slug, "mcp", draft_id=mcp_draft_id,
    )
    if (
        not mcp_draft
        or mcp_draft.get("revision") != mcp_revision
        or mcp_draft.get("content_hash") != mcp_content_hash
    ):
        raise ValueError("approved MCP draft changed before listing publication")

    mcp_validation = validate_mcp_payload(
        dev_slug, mcp_draft.get("effective_payload") or {},
    )
    if not mcp_validation["valid"]:
        blockers = "; ".join(
            str(item.get("message") or item.get("code") or "blocker")
            for item in (mcp_validation.get("blockers") or [])
        ) or "MCP payload is invalid"
        raise ValueError(
            f"MCP readiness changed before publication for {dev_slug}: {blockers}")
    # READ -> WRITE -> CHECK re-reads the current sources when the publication
    # runs, so a source snapshot that moved after queueing is not a review stop:
    # the flow verifies the fresh sources and publishes from verified facts.
    _publication_checkpoint(
        job, progress, "mcp_preflight", "MCP snapshot verified for publication",
    )

    if not progress.get("mcp_publication"):
        existing = db.get_publication_revision(
            dev_slug, "mcp", draft_id=mcp_draft["id"],
            draft_revision=mcp_draft["revision"],
            content_hash=mcp_draft["content_hash"],
        )
        if existing:
            # Replay: repair any delivery obligation/job missing from a crash
            # between the revision and its dispatch.
            delivery = _ensure_publication_deliveries(
                dev_slug, existing, sync_wix=bool(progress.get("sync_wix", True)))
            mcp_publication = {
                "publication_revision": existing,
                "draft_revision": mcp_draft["revision"],
                "deliveries": delivery["deliveries"],
                "wix_sync": delivery,
                "already_published": True,
                "confidence": existing.get("confidence"),
            }
        else:
            mcp_publication = complete_mcp_publication(
                _publication_job_with_progress(
                    job, {
                        **progress,
                        "draft_id": mcp_draft["id"],
                        "revision": mcp_draft["revision"],
                        "content_hash": mcp_draft["content_hash"],
                    },
                )
            )
        progress["mcp_publication"] = mcp_publication
        progress["confidence"] = mcp_publication.get("confidence")
    _publication_checkpoint(job, progress, "mcp_publish", "MCP publication verified")

    # The MCP facts are already recorded above; what remains is refreshing
    # Casamigo's researched investment brief so the product pages it reads keep
    # the latest analysis. An analysis failure is recorded in the job progress
    # and must not fail or reopen review for a publication already recorded.
    if not progress.get("investment_analysis"):
        _publication_checkpoint(
            job, progress, "investment_analysis",
            "Refreshing the researched investment brief",
        )
        try:
            investment_analysis = investment_analysis_service.run_stage(
                dev_slug,
                mcp_payload=mcp_draft.get("effective_payload") or {},
                force=False,
            )
        except Exception as exc:  # noqa: BLE001 - the MCP publication already stands
            progress["investment_analysis"] = {
                "status": "failed",
                "error": str(exc)[:500],
            }
            log.warning(
                "investment analysis failed after MCP publication for %s (job %s): %s",
                dev_slug, job.get("id"), str(exc)[:500],
            )
        else:
            progress["investment_analysis"] = investment_analysis
    return _publication_checkpoint(
        job, progress, "complete", "Listing published to MCP",
    )


def publish_mcp(dev_slug: str, *, draft_id: int, revision: int,
                payload_hash: str, actor: str = "admin",
                allow_incomplete_review: bool = False,
                override_reason: str | None = None) -> dict:
    draft = db.get_publication_draft(dev_slug, "mcp", draft_id=draft_id)
    if not draft:
        raise ValueError("MCP draft not found")
    if draft["revision"] != revision or draft["content_hash"] != payload_hash:
        raise db.RevisionConflict(draft["revision"])
    validation_result = validate_mcp_payload(dev_slug, draft["effective_payload"])
    if not validation_result["valid"]:
        raise ValueError("MCP draft is blocked: " + "; ".join(
            item["message"] for item in validation_result["blockers"]
        ))
    job = job_service.enqueue(
        "publish_mcp", dev_slug, requested_by=actor,
        progress={
            "draft_id": draft_id, "revision": revision,
            "content_hash": payload_hash,
            "workflow": LISTING_PUBLICATION_WORKFLOW,
            "flow": READ_WRITE_CHECK_FLOW,
        },
    )
    return {"job": job, "draft": draft}


# ── legacy copy gate (retired from publication/automatic paths) ──────────────
#
# Owner decision 2026-12-18 replaced this gate with READ -> WRITE -> CHECK; the
# publication worker and Wix delivery write the frozen `read_write_check`
# bundle instead. This helper remains for reference and direct legacy tests; no
# publication, automatic or delivery path calls `ensure_approved_copy`.

_COPY_BLOCK_MAX_ITEMS = 6
_COPY_BLOCK_MAX_CHARS = 900


class PublicationCopyBlocked(RuntimeError):
    """The public copy a publication would write did not pass the copy gate.

    `findings` is the reviewer's list (the unresolved ones are the reason) and
    `blockers` the codes a withheld block adds. Nothing was frozen on a revision
    and nothing was published when this is raised: a rejected bundle is never
    stored, and a withheld block is a blocker rather than filler.
    """

    def __init__(self, dev_slug: str, findings=None, blockers=None, *,
                 bundle_hash: str | None = None, revision_id: int | None = None):
        self.dev_slug = str(dev_slug)
        self.findings = list(findings or [])
        self.blockers = list(blockers or [])
        self.bundle_hash = bundle_hash
        self.revision_id = revision_id
        super().__init__(_copy_block_message(
            self.dev_slug, self.findings, self.blockers))


class PublicationFactDispute(PublicationCopyBlocked):
    """A source-backed fact conflict requiring a decision.

    `retryable=True` marks a budget exhaustion that stopped adjudication before
    the fact had been adjudicated twice (owner policy: one retry, two
    adjudications, then withdraw as unknown). The dispute is not settled and
    nothing was withheld, so a job runner may defer and re-run the publication
    instead of recording it as a content failure.
    """

    def __init__(self, dev_slug, findings=None, blockers=None, *, resolutions=None,
                 reason=None, retryable=False):
        super().__init__(dev_slug, findings, blockers)
        self.resolutions = list(resolutions or [])
        self.reason = str(reason or "a decision is needed")
        self.retryable = bool(retryable)
        details = [f"{r.get('field')}: observations "
                   f"{r.get('observations') or r.get('values') or r.get('supported_value') or 'unresolved'}; "
                   f"evidence {r.get('evidence') or r.get('quote') or 'not cited'}"
                   for r in self.resolutions]
        self.args = (f"fact dispute blocks publication of {dev_slug}: "
                     + ("; ".join(details) or self.reason)
                     + f"; decision needed: {self.reason}",)


def _copy_block_message(dev_slug: str, findings: list[dict],
                        blockers: list[dict]) -> str:
    """The blocking findings in one operator-readable line.

    A job records this as its error, so it names what is wrong and what to
    change instead of only saying that a gate refused.
    """
    items: list[str] = []
    for finding in findings:
        if finding.get("resolved"):
            continue
        problem = " ".join(str(finding.get("problem") or "").split())
        if not problem:
            continue
        instruction = " ".join(str(finding.get("instruction") or "").split())
        items.append(f"{finding.get('block') or 'copy'}: {problem}"
                     + (f" (fix: {instruction})" if instruction else ""))
    for blocker in blockers:
        problem = " ".join(str(blocker.get("problem") or "").split())
        if problem and not any(problem in item for item in items):
            items.append(f"{blocker.get('block') or blocker.get('code') or 'copy'}: "
                         f"{problem}")
    shown = items[:_COPY_BLOCK_MAX_ITEMS]
    message = (f"copy review blocked the publication of {dev_slug}: "
               + ("; ".join(shown) or "the public copy was rejected"))
    if len(items) > len(shown):
        message += f"; and {len(items) - len(shown)} further finding(s)"
    if len(message) > _COPY_BLOCK_MAX_CHARS:
        message = message[:_COPY_BLOCK_MAX_CHARS - 3].rstrip(" ;,") + "..."
    return message


def ensure_approved_copy(dev_slug: str, *, revision: dict | None = None,
                         payload: dict | None = None, complete=None,
                         refresh: bool = False,
                         settled: list[dict] | None = None) -> dict:
    """The public copy a listing may be published with, approved by the gate.

    Returns the `wix_content` bundle the consumer writes: the English blocks
    (title, SEO, intro, description, amenities) plus `es` from
    `wix_translation`, after `copy_review.review_copy` approved it.

    - A `revision` that already carries `generated_content` is returned as-is:
      no model call and no write, which is what makes a retry of a delivery
      free. `refresh=True` re-runs the gate and overwrites the freeze only for
      an explicit re-approval.
    - Otherwise the copy is generated from the effective payload — the pinned
      revision's own payload when one is given, so a revision N job can never
      review or freeze N+1's facts — reviewed with the review evidence
      (`listing_review._read_sources`), and frozen on the revision when one is
      given.
    - A refusal raises `PublicationCopyBlocked` carrying the findings. Nothing is
      frozen and nothing is published.

    Generation memoises its own input-keyed output (`wix_content_cache`); that is
    a cache of what a writer produced, not an approval, and the gate runs again
    for the same input. This function never writes a CMS field or adjudicates
    facts itself. `settled` supplies prior resolutions; pinned revisions do not
    change facts.
    """
    from . import copy_review, listing_review, wix_content, wix_translation

    dev = _dev(dev_slug)
    slug = str(dev["slug"])
    revision_id: int | None = None
    if revision is not None:
        if not isinstance(revision, dict) or revision.get("id") is None:
            raise ValueError("ensure_approved_copy needs a stored revision with an id")
        if str(revision.get("dev_slug") or slug) != slug:
            raise ValueError(
                f"revision {revision.get('id')} does not belong to {slug}")
        revision_id = int(revision["id"])
        frozen = revision.get("generated_content")
        if not refresh and isinstance(frozen, dict):
            return frozen
        pinned = revision.get("payload")
        if isinstance(pinned, dict) and pinned:
            if isinstance(payload, dict) and payload \
                    and content_hash(payload) != content_hash(pinned):
                raise ValueError(
                    f"revision {revision_id} pins its own approved payload; refusing "
                    "to review a different payload against it")
            effective = pinned
        else:
            effective = payload if isinstance(payload, dict) and payload \
                else catalog.build_payload(dev)
    else:
        effective = payload if isinstance(payload, dict) and payload \
            else catalog.build_payload(dev)

    bundle = wix_content.get_or_generate(dev, effective)
    if not isinstance(bundle, dict):
        raise ValueError("Wix copy generation did not return a content bundle")
    # Spanish is not optional: Wix resolves `/es` from translation content and
    # falls back to English silently, so the gate blocks an English-only bundle.
    spanish = wix_translation.get_or_generate(dev, effective, generated=bundle)
    if isinstance(spanish, dict) and spanish and bundle.get("es") is not spanish:
        bundle = {**bundle, "es": spanish}

    review = copy_review.review_copy(
        dev, effective, evidence=listing_review._read_sources(slug),
        generated=bundle, complete=complete, settled=settled,
    )
    if not review.get("approved"):
        raise PublicationCopyBlocked(
            slug, review.get("findings"), review.get("blockers"),
            bundle_hash=review.get("bundle_hash"), revision_id=revision_id,
        )
    approved = review.get("bundle") or bundle
    # What the gate refused to publish is part of the record: a withheld optional
    # block is an omission a reader can see on the item, and the revision should
    # explain it rather than leave only a shorter description.
    if review.get("warnings") or review.get("withheld"):
        approved = {**approved,
                    "copy_withheld": list(review.get("withheld") or []),
                    "copy_warnings": list(review.get("warnings") or [])}
    if revision_id is not None:
        # Freeze exactly what passed, on the revision it was reviewed for. A
        # repaired bundle is stored on the revision (whose identity is the
        # revision), never back into the input-keyed generation cache.
        db.update_revision_generated_content(slug, revision_id, approved)
        log.info("approved copy frozen on revision %s for %s (findings=%s)",
                 revision_id, slug, len(review.get("findings") or []))
    return approved


def _document_content_hash(doc: dict) -> str:
    """Content identity of a source document.

    A re-uploaded file keeps its identity when its extracted text is the same,
    so the hash is taken over whitespace-normalized text. Only image-only
    documents (no readable extracted text) fall back to the file md5.
    """
    text_path = doc.get("text_path")
    if text_path:
        try:
            path = Path(text_path)
            if path.is_file():
                text = path.read_text(encoding="utf-8", errors="ignore")
                normalized = " ".join(text.split())
                if normalized:
                    return "text:" + hashlib.sha256(
                        normalized.encode("utf-8")).hexdigest()
        except OSError:
            pass
    return "md5:" + str(doc.get("md5") or "")


def listing_source_fingerprint(dev_slug: str) -> str:
    """Identity of the source documents and mapping a content flow ran on."""
    docs = db.get_documents(dev_slug)
    by_content = {}
    for doc in docs:
        content_hash = _document_content_hash(doc)
        if content_hash in by_content:
            continue
        by_content[content_hash] = {
            "content_hash": content_hash,
            "shareable": doc.get("publicly_shareable", 1),
            "doc_type": catalog.effective_document_type(dev_slug, doc),
        }
    manifest = sorted(by_content.values(),
                      key=lambda item: item["content_hash"])
    mapping = db.get_current_drive_mapping(dev_slug) or {}
    body = {
        "documents": manifest,
        "mapping": {
            "folder_id": mapping.get("folder_id"),
            "revision": mapping.get("revision"),
            "mapping_state": mapping.get("mapping_state"),
            "folder_kind": mapping.get("folder_kind"),
        },
    }
    return hashlib.sha256(json.dumps(
        body, sort_keys=True, ensure_ascii=False, default=str,
    ).encode("utf-8")).hexdigest()


def _reuse_read_write_check_freeze(dev_slug: str,
                                   fingerprint: str) -> dict | None:
    """A frozen read_write_check result for this source fingerprint/version."""
    conn = db.get_conn()
    row = conn.execute(
        """SELECT generated_content_json FROM publication_revisions
           WHERE dev_slug=? AND target='mcp' AND status='succeeded'
             AND generated_content_json IS NOT NULL
             AND json_extract(generated_content_json, '$.flow')=?
             AND json_extract(generated_content_json, '$.flow_version')=?
             AND json_extract(generated_content_json, '$.source_fingerprint')=?
           ORDER BY id DESC LIMIT 1""",
        (dev_slug, READ_WRITE_CHECK_FLOW, READ_WRITE_CHECK_FLOW_VERSION,
         fingerprint),
    ).fetchone()
    if not row:
        return None
    try:
        frozen = json.loads(row["generated_content_json"])
    except (TypeError, ValueError):
        return None
    if not isinstance(frozen, dict):
        return None
    return frozen


def _freeze_read_write_check_result(result: dict, fingerprint: str) -> dict:
    bundle = result.get("bundle")
    if not isinstance(bundle, dict) or not bundle:
        raise RuntimeError("read_write_check returned no content bundle")
    frozen = copy.deepcopy(bundle)
    confidence = result.get("confidence")
    availability = result.get("availability")
    if availability is None and isinstance(confidence, dict):
        availability = confidence.get("availability")
    availability_confidence = result.get("availability_confidence")
    if not availability_confidence and isinstance(confidence, dict):
        availability_confidence = confidence.get("availability_confidence")
    listing_price = result.get("listing_price")
    price_source = result.get("price_source")
    if not price_source:
        price_source = ("price_list" if (
            listing_price or read_write_check.availability_listing_price(availability)
        ) else "none")
    price_source_document_id = result.get("price_source_document_id")
    price_source_as_of = result.get("price_source_as_of")
    if isinstance(availability, dict):
        price_source_document_id = (price_source_document_id
                                    or availability.get("source_document_id"))
        price_source_as_of = (price_source_as_of or availability.get("as_of"))
    notice_en = result.get("notice")
    notice_es = result.get("noticeEs")
    if not notice_en:
        notice_en = frozen.get("notice")
    if not notice_es:
        notice_es = frozen.get("noticeEs")
    if not (notice_en and notice_es) and price_source == "price_list":
        stale = read_write_check.availability_price_notice(availability) or {}
        notice_en = notice_en or stale.get("en")
        notice_es = notice_es or stale.get("es")
    frozen.update({
        "verified_facts": result.get("verified_facts"),
        "spec_rows": result.get("spec_rows"),
        "confidence": confidence,
        "fact_status": result.get("fact_status") or {},
        "availability": availability,
        "availability_confidence": availability_confidence,
        "price_source": price_source,
        "price_source_document_id": price_source_document_id,
        "price_source_as_of": price_source_as_of,
        "notice": str(notice_en or "").strip(),
        "noticeEs": str(notice_es or "").strip(),
        "listing_price": listing_price,
        "price_display": result.get("price_display"),
        "sources_newest": result.get("sources_newest"),
        "audit": list(result.get("audit") or []),
        "removed_sentences": list(result.get("removed_sentences") or []),
        "flow": READ_WRITE_CHECK_FLOW,
        "flow_version": READ_WRITE_CHECK_FLOW_VERSION,
        "source_fingerprint": fingerprint,
    })
    return frozen


def _read_write_check_freeze(dev_slug: str) -> dict:
    """Run READ -> WRITE -> CHECK, or reuse an unchanged frozen result.

    A provider outage is raised as the existing provider-unavailable error so
    the durable job worker defers the job with backoff.  A run that fails for a
    content reason (invalid output twice, no readable sources, rental refusal)
    raises a clear message and fails the job.
    """
    from . import llm_chain

    fingerprint = listing_source_fingerprint(dev_slug)
    reused = _reuse_read_write_check_freeze(dev_slug, fingerprint)
    if reused is not None:
        return copy.deepcopy(reused)
    try:
        result = read_write_check.run(dev_slug)
    except Exception as exc:  # noqa: BLE001 - provider outages defer, rest fail visibly
        lowered = str(exc).casefold()
        if (isinstance(exc, (llm_chain.LLMUnavailable,
                             read_write_check.ReadWriteCheckUnavailable))
                or bool(getattr(exc, "retryable", False))):
            raise
        if ("model unavailable" in lowered
                or "provider in the chain refused" in lowered
                or "no provider answered" in lowered):
            raise llm_chain.LLMUnavailable(str(exc)) from exc
        raise RuntimeError(
            f"listing content flow failed for {dev_slug}: {exc}") from exc
    status = str(result.get("status") or "failed")
    if status != "ok":
        errors = "; ".join(
            str(item) for item in (result.get("errors") or []) if str(item).strip()
        ) or "unknown error"
        lowered = errors.casefold()
        outage = (
            result.get("failure_kind") == "provider_unavailable"
            or "model unavailable" in lowered
            or "provider in the chain refused" in lowered
            or "no provider answered" in lowered
        )
        if outage:
            raise llm_chain.LLMUnavailable(errors)
        if status == "refused":
            raise RuntimeError(
                f"listing content flow refused {dev_slug}: {errors}")
        raise RuntimeError(
            f"listing content flow failed for {dev_slug}: {errors}")
    frozen = _freeze_read_write_check_result(result, fingerprint)
    return frozen


def _fact_value(facts: dict, field: str):
    entry = (facts or {}).get(field)
    if isinstance(entry, dict):
        return entry.get("value")
    return entry


def _fact_range(facts: dict, field: str):
    value = _fact_value(facts, field)
    if isinstance(value, (list, tuple)):
        if not value:
            return None, None
        if len(value) == 1:
            return value[0], value[0]
        return value[0], value[1]
    if isinstance(value, (int, float)) and not isinstance(value, bool):
        return value, value
    return None, None


def _fact_text(facts: dict, field: str) -> str | None:
    value = _fact_value(facts, field)
    if value is None or isinstance(value, (dict, list, tuple)):
        return None
    text = str(value).strip()
    return text or None


def _fact_number(facts: dict, field: str):
    value = _fact_value(facts, field)
    if isinstance(value, bool) or not isinstance(value, (int, float)):
        return None
    return value


def _fact_list(facts: dict, field: str) -> list[str] | None:
    value = _fact_value(facts, field)
    if isinstance(value, list):
        items = [str(item).strip() for item in value if str(item or "").strip()]
        return items or None
    if isinstance(value, str) and value.strip():
        return [value.strip()]
    return None


def _scalar_from_bounds(low, high):
    if low is None and high is None:
        return None
    if low is None:
        return high
    if high is None:
        return low
    return low if low == high else high


def _apply_verified_facts_to_payload(payload: dict, verified_facts: dict) -> dict:
    """Set every fact-owned structured field from verified facts, or null.

    Price, currency, city, slug and listing type are identity/policy and stay
    exactly as the draft had them.  A fact without a verified quote is cleared
    to null so the consumer fields and the written prose cannot disagree.
    """
    data = copy.deepcopy(payload if isinstance(payload, dict) else {})
    if not isinstance(verified_facts, dict):
        # A legacy or stubbed frozen bundle that carries no fact sheet leaves
        # the draft's structured fields alone.
        return data
    structured = data.get("structured")
    if not isinstance(structured, dict):
        structured = {}
        data["structured"] = structured
    development = data.get("development")
    if not isinstance(development, dict):
        development = {}
        data["development"] = development
    facts = verified_facts

    def place(container: dict, key: str, value) -> None:
        # A verified fact is written everywhere the consumer reads it; a fact
        # the flow could not verify is explicitly null so no stale draft value
        # and no prose can disagree with the consumer field.
        container[key] = value

    size_low, size_high = _fact_range(facts, "size_m2")
    place(structured, "size_m2_min", size_low)
    place(structured, "size_m2_max", size_high)
    place(data, "size_m2_min", size_low)
    place(data, "size_m2_max", size_high)

    interior_low, interior_high = _fact_range(facts, "interior_m2")
    place(structured, "interior_m2_min", interior_low)
    place(structured, "interior_m2_max", interior_high)

    lot_low, lot_high = _fact_range(facts, "lot_area_m2")
    place(structured, "lot_area_m2_min", lot_low)
    place(structured, "lot_area_m2_max", lot_high)
    place(data, "lot_area_m2_min", lot_low)
    place(data, "lot_area_m2_max", lot_high)

    bed_low, bed_high = _fact_range(facts, "bedrooms")
    place(structured, "bedrooms_min", bed_low)
    place(structured, "bedrooms_max", bed_high)
    place(structured, "bedrooms", _scalar_from_bounds(bed_low, bed_high))

    bath_low, bath_high = _fact_range(facts, "bathrooms")
    place(structured, "bathrooms_min", bath_low)
    place(structured, "bathrooms_max", bath_high)
    place(structured, "bathrooms", _scalar_from_bounds(bath_low, bath_high))

    park_low, park_high = _fact_range(facts, "parking")
    place(structured, "garage_spaces_min", park_low)
    place(structured, "garage_spaces_max", park_high)
    place(structured, "garage_spaces", _scalar_from_bounds(park_low, park_high))

    unit_types = _fact_list(facts, "unit_types")
    place(structured, "unit_types", ", ".join(unit_types) if unit_types else None)
    place(structured, "amenities", _fact_list(facts, "amenities"))
    place(structured, "highlights", _fact_list(facts, "highlights"))
    property_type = _fact_text(facts, "property_type")
    place(structured, "property_type", property_type)
    place(development, "property_type", property_type)
    zone = _fact_text(facts, "zone")
    place(structured, "zone", zone)
    place(structured, "region", zone)
    place(development, "zone", zone)
    developer = _fact_text(facts, "developer")
    place(structured, "developer", developer)
    place(structured, "developer_name", developer)
    place(structured, "total_units", _fact_number(facts, "total_units"))
    place(structured, "floors", _fact_number(facts, "floors"))
    delivery_entry = facts.get("delivery")
    delivery_value = (delivery_entry.get("value")
                      if isinstance(delivery_entry, dict) else delivery_entry)
    delivery_text = (
        read_write_check._render_delivery(delivery_value, "en")
        if delivery_value else None
    )
    place(structured, "delivery", delivery_text)
    place(development, "delivery", delivery_text)
    place(development, "developer", developer)

    # The newest verified price-list / availability snapshot is THE listing
    # price. Keep the document's currency as the source currency; the USD
    # display comes from the existing wix_content FX path. Without a verified
    # listed range there is no amount at all: the listing is price on request,
    # never the superseded catalog/frozen price.
    availability_entry = facts.get("availability")
    availability_value = (
        availability_entry.get("value")
        if isinstance(availability_entry, dict) else None
    )
    price_info = read_write_check.availability_listing_price(
        availability_value, structured,
        {"currency": structured.get("currency") or development.get("currency")},
    )
    if price_info:
        source_currency = price_info.get("currency")
        source_range = price_info.get("price_range") or ""
        subject_kind = str(
            structured.get("subject_kind")
            or (structured.get("price") or {}).get("subject_kind")
            or "development"
        ).strip().casefold()
        if subject_kind not in {"development", "unit"}:
            subject_kind = "development"
        listing_type = (
            structured.get("listing_type") or development.get("listing_type")
            or development.get("status")
        )
        price_fact = None
        try:
            from . import facts as facts_module

            price_fact = facts_module.build_price_fact(
                source_range,
                currency=source_currency,
                currency_evidence="model",
                listing_type=listing_type,
                source="price_list",
                issued_at=price_info.get("as_of"),
                observed_at=price_info.get("as_of"),
                subject=price_info.get("source_document_id"),
                scope="development",
                subject_kind=subject_kind,
                source_kind="price_list",
            ).as_dict()
        except Exception:  # noqa: BLE001 - keep the verified range without typed fact
            price_fact = None
        if price_fact is not None:
            structured["price"] = price_fact
            structured["currency_source"] = price_fact.get("currency_source")
        structured["price_range"] = source_range
        development["price_range"] = source_range
        structured["currency"] = source_currency
        structured["price_source"] = "price_list"
        structured["price_source_document_id"] = price_info.get("source_document_id")
        structured["price_as_of"] = price_info.get("as_of")
        displayed = price_info.get("price_display")
        if displayed:
            structured["price_usd_range_display"] = displayed
    else:
        # No verified listed range: clear every structured price field so no
        # consumer can render the old catalog/frozen amount.
        place(structured, "price", None)
        place(structured, "price_range", None)
        place(structured, "price_usd_range_display", None)
        place(structured, "currency_source", None)
        place(structured, "price_as_of", None)
        place(structured, "price_source_document_id", None)
        place(structured, "price_source", "none")
        place(development, "price_range", None)
    return data


def complete_mcp_publication(job: dict) -> dict:
    progress = db._decode_json(job.get("progress_json")) or {}
    dev_slug = job["dev_slug"]
    draft = db.get_publication_draft(
        dev_slug, "mcp", draft_id=progress.get("draft_id"))
    if (not draft or draft.get("revision") != progress.get("revision")
            or draft.get("content_hash") != progress.get("content_hash")):
        raise ValueError("approved MCP draft changed before publication")
    existing = db.get_publication_revision(
        dev_slug, "mcp", draft_id=draft["id"],
        draft_revision=draft["revision"], content_hash=draft["content_hash"],
    )
    if existing:
        # Replay: the revision already exists, but the delivery obligations (and
        # their jobs) may not — a crash between the revision and the dispatch
        # left them missing. Repair them instead of returning early.
        db.update_publication_draft_status(draft["id"], "published")
        delivery = _ensure_publication_deliveries(
            dev_slug, existing,
            sync_wix=bool(progress.get("sync_wix", True)))
        return {
            "publication_revision": existing,
            "draft_revision": draft["revision"],
            "deliveries": delivery["deliveries"],
            "wix_sync": delivery,
            "already_published": True,
            "confidence": existing.get("confidence"),
        }
    frozen_content = _read_write_check_freeze(dev_slug)
    published_payload = _apply_verified_facts_to_payload(
        draft.get("effective_payload")
        if isinstance(draft.get("effective_payload"), dict) else {},
        frozen_content.get("verified_facts"),
    )
    targets = _publication_delivery_targets(
        dev_slug, published_payload,
        sync_wix=bool(progress.get("sync_wix", True)),
    )
    created = db.create_publication_with_deliveries(
        dev_slug, "mcp", payload=published_payload,
        content_hash=draft["content_hash"], delivery_targets=targets,
        delivery_states=_publication_delivery_states(targets),
        delivery_errors=_publication_delivery_errors(targets),
        draft_id=draft["id"],
        draft_revision=draft["revision"], status="succeeded",
        requested_by=job.get("requested_by"), job_id=job["id"],
        generated_content=frozen_content,
    )
    revision = created["revision"]
    db.update_publication_draft_status(draft["id"], "published")
    db.record_change_event(
        "mcp_published", "info", "operations", f"MCP draft published for {dev_slug}",
        dev_slug=dev_slug, job_id=job["id"],
        details={"revision": draft["revision"],
                 "flow": READ_WRITE_CHECK_FLOW,
                 "confidence": (frozen_content.get("confidence") or {}).get("level")},
        dedupe_key=f"mcp_published:{dev_slug}:{draft['revision']}",
    )
    # The price this approval publishes becomes a point in the development's
    # history, so a listing can show how its asking price moved (§5.6). Written
    # from the revision, never from a scan: a scan is a reading, a revision is
    # what was published.
    try:
        from . import price_history
        price_history.record(dev_slug, published_payload,
                             approved_at=revision.get("created_at") or db._now(),
                             revision_id=revision.get("id"))
    except Exception:  # noqa: BLE001 - history must not fail a publication
        log.exception("price history not recorded for %s", dev_slug)
    # Consumers follow the approved facts. This is the one dispatch mechanism:
    # it reads the durable obligations the revision created and queues a job for
    # each one that is still owed.
    wix_sync = dispatch_deliveries(dev_slug, revision["id"])
    rebuild_pipeline_state(dev_slug)
    return {"publication_revision": revision, "draft_revision": draft["revision"],
            "deliveries": created["deliveries"], "wix_sync": wix_sync,
            "confidence": frozen_content.get("confidence")}


def _publication_delivery_targets(dev_slug: str, payload: dict, *,
                                  sync_wix: bool = True) -> list[str]:
    """Which consumer obligations a revision creates.

    `wix` for a non-rental development that is already linked to the live
    Headless `Listings` collection, or whose first publication has no Wix link
    yet: that delivery creates the Headless item once and pins its id, so later
    publications use the pinned update path (owner decision 2026-12-15). A
    retired link (the old Editor `Recipes` collection) or a link that is not the
    configured Headless `Listings` target is treated exactly like no link: it is
    a first publication that creates the Headless item and replaces the stale
    row. A draft or other non-live Headless link keeps its old behavior: it is
    not an automatic create or update target. Rentals are
    excluded: they use their own Wix-only workflow and are not synchronised by a
    sale publication. `atlas` is always recorded, but `blocked`: this repository
    has no Atlas consumer adapter, so there is no receipt to write and no green
    state to fabricate.
    """
    targets = ["atlas"]
    if not sync_wix:
        return targets
    from . import wix_content

    source_payload = payload if isinstance(payload, dict) else {}
    dev = _dev(dev_slug)
    source_dev = {**dev, **(source_payload.get("development") or {})}
    if wix_content.is_rental_listing(
            source_dev, source_payload.get("structured") or {}):
        return targets
    link = db.get_wix_link(dev_slug)
    retired_or_foreign = bool(
        link
        and (
            str(link.get("link_state") or "") == "retired"
            or not wix_service.is_listing_target(link)
        )
    )
    linked_live = bool(
        link and link.get("link_state") == "linked"
        and wix_service.is_listing_target(link)
    )
    if linked_live or link is None or retired_or_foreign:
        targets.append("wix")
    return targets


ATLAS_BLOCKED_REASON = "no Atlas consumer adapter configured"

# A hold can be released only for a consumer this repository can actually write.
# `atlas` has no adapter, so releasing it would turn `blocked` into an eligible
# delivery with nothing behind it.
RELEASABLE_DELIVERY_TARGETS = ("wix",)


def _publication_delivery_states(targets) -> dict:
    """A consumer under a release hold records what is owed, but dispatches
    nothing. The hold is checked when the obligation is written, so a new
    publication cannot quietly write a held consumer."""
    states = {}
    for target in targets:
        if db.get_delivery_hold(target):
            states[target] = "held"
        else:
            states[target] = "blocked" if target == "atlas" else "pending"
    return states


def _publication_delivery_errors(targets) -> dict:
    errors = {target: ATLAS_BLOCKED_REASON
              for target in targets if target == "atlas"}
    for target in targets:
        hold = db.get_delivery_hold(target)
        if hold:
            errors[target] = "held: " + str(hold.get("reason") or "release hold")
    return errors


def release_delivery_hold(target: str, *, actor: str = "operator") -> dict:
    """Lift a consumer hold and dispatch what was held for the current revisions.

    Only the latest approved revision of a development is owed; an older held
    obligation is `superseded` rather than written after a newer publication.

    Releasing is resumable. Clearing the hold and dispatching are two steps, so a
    crash between them leaves held obligations with no hold row; calling release
    again then resumes from those obligations instead of reporting `no_hold` and
    leaving them stuck. A second release after a completed one finds neither a
    hold nor a held obligation and is a no-op, and dispatch itself is keyed per
    revision, so replay cannot queue a second write.

    Only a consumer this repository can actually write is releasable. `atlas` has
    no adapter, so its obligation stays `blocked`/`held`: releasing it would
    fabricate an eligible delivery with nothing behind it.
    """
    target = str(target or "").strip()
    if target not in RELEASABLE_DELIVERY_TARGETS:
        return {"target": target, "status": "no_adapter", "released": [],
                "reason": (f"{target or 'target'} has no consumer adapter in this "
                           "repository; its delivery stays blocked")}
    hold = db.get_delivery_hold(target)
    waiting = db.held_deliveries(target)
    if not hold and not waiting:
        return {"target": target, "status": "no_hold", "released": []}
    status = "released" if hold else "resumed"
    if hold:
        db.clear_delivery_hold(target)
    released, superseded, failed = [], [], []
    for delivery in waiting:
        dev_slug = str(delivery.get("dev_slug") or "")
        revision_id = int(delivery.get("revision_id") or 0)
        latest = db.get_latest_publication_revision(dev_slug, "mcp")
        if not latest or int(latest.get("id") or 0) != revision_id:
            db.mark_delivery(dev_slug, revision_id, target, state="superseded")
            superseded.append({"dev_slug": dev_slug, "revision_id": revision_id})
            continue
        db.mark_delivery(dev_slug, revision_id, target, state="pending",
                         clear_error=True)
        try:
            result = dispatch_deliveries(dev_slug, revision_id)
            released.append({"dev_slug": dev_slug, "revision_id": revision_id,
                             "dispatch": result})
        except Exception as exc:  # noqa: BLE001 - one failure must not stop the rest
            db.mark_delivery(dev_slug, revision_id, target,
                             state="failed", last_error=str(exc)[:500])
            failed.append({"dev_slug": dev_slug, "error": str(exc)[:200]})
    return {"target": target, "status": status,
            "released": released, "superseded": superseded, "failed": failed,
            "actor": actor}


def _ensure_publication_deliveries(dev_slug: str, revision: dict, *,
                                   sync_wix: bool = True) -> dict:
    """Repair missing obligations for an already-created revision, then dispatch."""
    targets = _publication_delivery_targets(
        dev_slug, revision.get("payload") or {}, sync_wix=sync_wix)
    db.ensure_publication_deliveries(
        dev_slug, revision["id"], targets,
        delivery_states=_publication_delivery_states(targets),
        delivery_errors=_publication_delivery_errors(targets),
    )
    return dispatch_deliveries(dev_slug, revision["id"])


def dispatch_deliveries(dev_slug: str, revision_id: int) -> dict:
    """Queue one job per outstanding `wix` obligation of an approved revision.

    The revision is the unit of truth: the job carries its id, the worker loads
    exactly that payload, and a newer approved revision supersedes an older
    obligation instead of racing it. `atlas` (no adapter) and a revision that is
    no longer current are never dispatched. Blockers are recorded on the
    obligation, not raised: the publication is already recorded.
    """
    revision_id = int(revision_id)
    revision = db.get_publication_revision_by_id(revision_id)
    if not revision or revision.get("dev_slug") != dev_slug:
        raise ValueError(f"unknown publication revision: {revision_id}")
    latest = db.get_latest_publication_revision(dev_slug, "mcp")
    current_id = int(latest["id"]) if latest and latest.get("id") else None

    results = []
    for delivery in db.list_publication_deliveries(dev_slug, revision_id):
        target = str(delivery.get("target") or "")
        entry = {"target": target, "revision_id": revision_id,
                 "state": delivery.get("state")}
        if target != "wix":
            entry["status"] = "not_dispatched"
            results.append(entry)
            continue
        if delivery.get("state") not in {"pending", "failed", "delivered"}:
            entry["status"] = f"already_{delivery.get('state')}"
            results.append(entry)
            continue
        # A hold set after this obligation was created must reach it too: a
        # pending/failed/delivered obligation would otherwise dispatch a job that
        # is now forbidden to write. The obligation becomes `held`, which keeps
        # what is owed without a dispatch, and release picks it up from there.
        hold = db.get_delivery_hold("wix")
        if hold:
            reason = "held: " + str(hold.get("reason") or "release hold")
            db.mark_delivery(dev_slug, revision_id, "wix", state="held",
                             last_error=reason)
            entry["status"] = "held"
            entry["reason"] = reason[:500]
            results.append(entry)
            continue
        if current_id is not None and current_id != revision_id:
            db.mark_delivery(dev_slug, revision_id, "wix", state="superseded")
            entry["status"] = "superseded"
            entry["reason"] = "a newer approved revision exists"
            results.append(entry)
            continue

        link = db.get_wix_link(dev_slug)
        retired_or_foreign = bool(
            link
            and (
                str(link.get("link_state") or "") == "retired"
                or not wix_service.is_listing_target(link)
            )
        )
        first_publication = link is None or retired_or_foreign
        expected_item_id = (
            None if first_publication
            else str((link or {}).get("item_id") or "").strip() or None
        )
        # A delivered-but-unverified obligation is a crash between the write and
        # its verification: re-run the pinned sync to record verification, under
        # a distinct key so the already-succeeded write job cannot short-circuit
        # it. There is still one verification path (the adapter's readback).
        is_verify_repair = delivery.get("state") == "delivered"
        idempotency_key = (
            f"delivery:{revision_id}:wix:verify" if is_verify_repair
            else f"delivery:{revision_id}:wix"
        )
        prior = db.get_job_by_idempotency_key(idempotency_key)
        if prior and prior.get("status") in {"queued", "running", "succeeded"}:
            entry.update(status=f"already_{prior['status']}", job_id=prior.get("id"))
            results.append(entry)
            continue
        progress = {
            "confirmation": wix_service.confirmation_token(dev_slug),
            "mcp_publication_revision_id": revision_id,
            "wix_item_id": expected_item_id,
            "trigger": "delivery_obligation",
            "delivery_repair": is_verify_repair,
        }
        if first_publication:
            # No local link yet: this delivery may create the Headless item
            # once, then pin it. A retry after a crash between create and pin
            # keeps this flag and finds the item by slug instead of creating a
            # duplicate.
            progress["first_publication"] = True
        try:
            wix_job = job_service.enqueue(
                "sync_wix_listing", dev_slug,
                requested_by="mcp-publication",
                progress=progress,
                idempotency_key=idempotency_key,
            )
        except ValueError as exc:
            db.mark_delivery(dev_slug, revision_id, "wix", state="blocked",
                             last_error=str(exc))
            entry["status"] = "blocked"
            entry["reason"] = str(exc)[:500]
            results.append(entry)
            continue
        status = (
            "queued" if wix_job.get("status") == "queued"
            else "already_active" if wix_job.get("idempotency_key") != idempotency_key
            else wix_job.get("status") or "queued"
        )
        entry.update(status=status, job_id=wix_job.get("id"))
        results.append(entry)

    return {"revision_id": revision_id, "deliveries": results,
            "status": ("dispatched" if any(item.get("status") == "queued"
                                           for item in results) else "no_op")}


