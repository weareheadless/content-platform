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
import os
import socket
import threading
import time
from html.parser import HTMLParser
from pathlib import Path
from urllib.parse import quote, urlparse

from . import catalog, config, db, development_service, extract_info, job_service, links, normalize
from . import publication_snapshot
from . import webflow_service
from .html_utils import escape_html_text

log = logging.getLogger(__name__)

SCHEMA_VERSION = "ops.v1"
SOURCE_KIND = "basetotal_drive"
LISTING_PUBLICATION_JOB = "publish_listing"
AUTOMATIC_LISTING_UPDATE_JOB = "auto_update_listing"
LISTING_PUBLICATION_CONFIRMATION_PREFIX = "publish-listing:"
FULL_REPUBLISH_CONFIRMATION_PREFIX = "full-republish:"
OVERVIEW_REFRESH_CONFIRMATION_PREFIX = "refresh-overview:"
NEIGHBORHOOD_REFRESH_CONFIRMATION_PREFIX = "refresh-neighborhood:"
BROCHURE_REFRESH_CONFIRMATION_PREFIX = "refresh-brochure:"
# Bump when source_grounded_listing_introduction changes so an approved
# Overview refresh is not deduplicated against output from an earlier writer.
OVERVIEW_REFRESH_WRITER_VERSION = "4"
AUTOMATIC_LISTING_UPDATE_CONFIRMATION_PREFIX = "automatic-update:"
LISTING_PUBLICATION_WORKFLOW = "listing_publication_v1"
_AUTO_LINK_ITEMS_TTL_SECONDS = 30.0
_AUTO_LINK_ITEMS_AT = 0.0
_AUTO_LINK_ITEMS: list[dict] = []
SOURCE_EVENTS = {
    "source_changes_available", "file_added", "file_changed", "file_removed",
    "images_added", "price_list_added", "price_list_changed",
}
FATAL_REVIEW_CASES = {
    "duplicate_root", "shared_parent", "identity_mismatch", "unreachable_source",
    "pipeline_failure", "validation_failure",
}
MCP_RICH_KEYS = {"description", "summary"}
WEBFLOW_RICH_KEYS = {
    "introduction", "investment_summary", "financing_html", "neighborhood",
    "investment_thesis", "related_properties_html",
}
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
    if isinstance(value, str) and key in (MCP_RICH_KEYS | WEBFLOW_RICH_KEYS):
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
    dev = _dev(dev_slug)
    payload = catalog.build_payload(dev, include_published=False)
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


def _mcp_draft_view(draft: dict | None, effective: dict, validation: dict) -> dict:
    """Provide the shape accepted by Webflow validation for an unsaved draft."""
    if draft:
        view = dict(draft)
        view["validation"] = validation
        return view
    return {
        "draft": None,
        "revision": 0,
        "effective_payload": effective,
        "validation": validation,
    }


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
    """Combine MCP blockers with only the Webflow blockers automation cannot fix."""
    blockers = list(preflight.get("mcp_validation", {}).get("blockers") or [])
    if not webflow_service.property_configured():
        blockers.append({
            "code": "webflow_not_configured", "field": "integration",
            "message": "Property Listings integration is not configured",
        })
    elif not blockers:
        reason = webflow_service.property_listing_pipeline_block_reason(
            dev_slug,
            structured=(preflight.get("mcp_effective") or {}).get("structured") or {},
        )
        if reason:
            if reason.startswith("Missing full listing configuration"):
                code = "webflow_configuration_required"
            else:
                code = "webflow_pipeline_blocked"
            blockers.append({
                "code": code, "field": "webflow.pipeline", "message": reason,
            })

    # The composite job publishes MCP first and resolves/creates a reviewed
    # Property Listing before it generates the Webflow draft. Neither is a
    # reason to stop the button before the worker can safely attempt it.
    automation_blockers = {"mcp_publication_required", "webflow_link_required"}
    blockers.extend(
        item for item in (preflight.get("webflow_validation", {}).get("blockers") or [])
        if item.get("code") not in automation_blockers
    )
    return _unique_blockers(blockers)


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
    mcp_view = _mcp_draft_view(mcp_draft, mcp_effective, mcp_validation)

    current_webflow = db.get_publication_draft(dev_slug, "webflow")
    generated_webflow = build_webflow_generated_payload(dev_slug, mcp_view)
    webflow_overrides = (current_webflow or {}).get("overrides") or {}
    webflow_effective = _sanitize(_merge(generated_webflow, webflow_overrides))
    webflow_validation = validate_webflow_payload(
        dev_slug, webflow_effective, mcp_draft=mcp_view,
        require_reviewed_link=False,
    )
    preflight = {
        "dev": dev,
        "mcp_draft": mcp_draft,
        "mcp_generated": generated_mcp,
        "mcp_effective": mcp_effective,
        "mcp_validation": mcp_validation,
        "webflow_draft": current_webflow,
        "webflow_generated": generated_webflow,
        "webflow_effective": webflow_effective,
        "webflow_validation": webflow_validation,
    }
    preflight["blockers"] = _publication_blockers(dev_slug, preflight)
    preflight["ready"] = not preflight["blockers"]
    return preflight


def _published_snapshot_is_current(dev_slug: str, preflight: dict) -> bool:
    mcp_draft = preflight.get("mcp_draft")
    webflow_draft = preflight.get("webflow_draft")
    if not mcp_draft or not webflow_draft:
        return False
    mcp_revision = _draft_revision(mcp_draft)
    mcp_publication = db.get_latest_publication_revision(dev_slug, "mcp")
    if not mcp_publication or mcp_publication.get("draft_revision") != mcp_revision:
        return False
    if mcp_draft.get("generated_payload") != preflight.get("mcp_generated"):
        return False
    webflow_publication = db.get_latest_publication_revision(dev_slug, "webflow")
    if not webflow_publication:
        return False
    if webflow_publication.get("draft_revision") != _draft_revision(webflow_draft):
        return False
    if webflow_draft.get("base_revision") != mcp_revision:
        return False
    if any(
        item.get("code") not in {"mcp_publication_required", "webflow_link_required"}
        for item in (preflight.get("webflow_validation", {}).get("blockers") or [])
    ):
        return False
    link = db.get_webflow_link(dev_slug, webflow_service.PROPERTY_COLLECTION)
    return bool(link and link.get("link_state") in webflow_service.REVIEWED_LINK_STATES)


def _property_listing_has_been_published(dev_slug: str, link: dict | None = None) -> bool:
    """Return whether a Property Listing is already a live, operator-approved item.

    New staged items are linked before their first publication so the pipeline
    can resume safely. They must not be auto-published just because a later
    source scan happens to touch the development. A publication revision is
    the strongest signal; legacy reviewed links are treated as live unless
    they were created by the staged pipeline and have never been published.
    """
    if db.get_latest_publication_revision(dev_slug, "webflow"):
        return True
    link = link or db.get_webflow_link(dev_slug, webflow_service.PROPERTY_COLLECTION)
    if not link or link.get("link_state") not in webflow_service.REVIEWED_LINK_STATES:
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
    legacy = db.get_active_job(webflow_service.PROPERTY_LISTING_PIPELINE_JOB, dev_slug)
    if legacy:
        return {
            "state": "publishing", "label": "Publishing...", "issue_count": 0,
            "job_id": legacy.get("id"), "stage": legacy.get("stage"),
            "review_section": None, "issues": [],
        }

    property_link = db.get_webflow_link(dev_slug, webflow_service.PROPERTY_COLLECTION)
    already_live = _property_listing_has_been_published(dev_slug, property_link)
    if _published_snapshot_is_current(dev_slug, preflight):
        return {
            "state": "published", "label": "Published", "issue_count": 0,
            "job_id": None, "stage": None, "review_section": None, "issues": [],
            "automatic": bool(already_live),
        }

    blockers = preflight.get("blockers") or []
    if blockers:
        section = "readiness"
        if any(item.get("code", "").startswith("webflow_") for item in blockers):
            section = "webflow"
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

    Webflow correctly repeats a missing map point as missing latitude,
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
    price = structured.get("price_range") or development.get("price_range") or dev.get("price_range")
    parsed = normalize.parse_price_range(price) if price else {}
    currency = (structured.get("currency") or parsed.get("currency") or "").strip()
    if parsed.get("min") is None or not currency:
        blocker("price_required", "structured.price_range", "A meaningful price with currency is required")
    else:
        reason = implausible_price(parsed, currency, structured.get("listing_type") or dev.get("listing_type"))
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


def build_webflow_generated_payload(dev_slug: str, mcp_draft: dict | None = None) -> dict:
    dev = _dev(dev_slug)
    mcp_draft = mcp_draft or get_mcp_draft(dev_slug)
    mcp_revision = _draft_revision(mcp_draft)
    mcp_payload = _draft_effective_payload(mcp_draft)
    field_map = dict(webflow_service._PROPERTY_FIELD_FALLBACKS)
    fields = webflow_service.property_listing_fields(
        dev, field_map=field_map, mcp_payload=mcp_payload,
    )
    return {
        "mcp_revision": mcp_revision,
        "fields": fields,
        "field_manifest": webflow_service.property_field_manifest(field_map),
    }


def validate_webflow_payload(dev_slug: str, payload: dict, *,
                             mcp_draft: dict | None = None,
                             require_reviewed_link: bool = True) -> dict:
    mcp_draft = mcp_draft or get_mcp_draft(dev_slug)
    blockers = []
    warnings = []
    mcp_validation = mcp_draft.get("validation") or {}
    if not mcp_validation.get("valid"):
        blockers.append({"code": "mcp_not_ready", "field": "mcp", "message": "MCP draft must be ready before Webflow publication"})
    mcp_revision = (mcp_draft.get("draft") or {}).get("revision") or mcp_draft.get("revision") or 0
    if _published_revision(dev_slug, "mcp") != mcp_revision:
        blockers.append({
            "code": "mcp_publication_required", "field": "mcp.published_revision",
            "message": "The current MCP revision must be published before Webflow publication",
        })
    fields = payload.get("fields") or {}
    manifest = payload.get("field_manifest") or webflow_service.property_field_manifest(
        dict(webflow_service._PROPERTY_FIELD_FALLBACKS),
    )
    for entry in manifest:
        if entry.get("kind") != "required":
            continue
        field = entry.get("field_name")
        if not field or webflow_service._has_value(fields.get(field)):
            continue
        logical = entry.get("logical_name") or field
        blockers.append({
            "code": f"{logical}_required", "field": f"fields.{field}",
            "message": f"Webflow {logical} is required",
        })
    if not webflow_service.property_configured():
        blockers.append({"code": "webflow_not_configured", "field": "integration", "message": "Property Listings integration is not configured"})
    link = db.get_webflow_link(dev_slug, webflow_service.PROPERTY_COLLECTION)
    reviewed_link = bool(
        link and link.get("link_state") in webflow_service.REVIEWED_LINK_STATES
    )
    if not reviewed_link:
        if require_reviewed_link:
            blockers.append({"code": "webflow_link_required", "field": "link", "message": "A reviewed Property Listing link is required"})
        else:
            warnings.append({
                "code": "webflow_link_pending", "field": "link",
                "message": "The listing publication pipeline will create the Property Listing link before Webflow publication",
            })
    if fields.get("introduction") and "<script" in fields["introduction"].lower():
        blockers.append({"code": "unsafe_html", "field": "fields.introduction", "message": "Rich HTML contains unsafe content"})
    return {
        "valid": not blockers, "blockers": blockers, "warnings": warnings,
        "direct_publishable": bool(reviewed_link and not blockers),
        "field_manifest": manifest,
    }


def get_webflow_draft(dev_slug: str) -> dict:
    _dev(dev_slug)
    draft = db.get_publication_draft(dev_slug, "webflow")
    mcp_draft = get_mcp_draft(dev_slug)
    if not draft:
        generated = build_webflow_generated_payload(dev_slug, mcp_draft)
        validation_result = validate_webflow_payload(
            dev_slug, generated, mcp_draft=mcp_draft,
            require_reviewed_link=False,
        )
        return {"draft": None, "generated_payload": generated,
                "effective_payload": generated, "overrides": {},
                "validation": validation_result,
                "mcp_revision": generated.get("mcp_revision"),
                "field_manifest": generated.get("field_manifest") or [],
                }
    draft["field_manifest"] = (
        (draft.get("effective_payload") or {}).get("field_manifest")
        or (draft.get("validation") or {}).get("field_manifest")
        or webflow_service.property_field_manifest(
            dict(webflow_service._PROPERTY_FIELD_FALLBACKS),
        )
    )
    draft["validation"] = validate_webflow_payload(
        dev_slug, draft.get("effective_payload") or {}, mcp_draft=mcp_draft,
        require_reviewed_link=False,
    )
    return draft


def generate_webflow_draft(dev_slug: str, *, actor: str = "admin",
                           expected_revision: int | None = None,
                           mcp_draft: dict | None = None) -> dict:
    current_mcp = mcp_draft or get_mcp_draft(dev_slug)
    generated = build_webflow_generated_payload(dev_slug, current_mcp)
    current = db.get_publication_draft(dev_slug, "webflow")
    overrides = (current or {}).get("overrides") or {}
    effective = _sanitize(_merge(generated, overrides))
    validation_result = validate_webflow_payload(
        dev_slug, effective, mcp_draft=current_mcp,
        require_reviewed_link=False,
    )
    draft = db.save_publication_draft(
        dev_slug, "webflow", generated_payload=generated, overrides=overrides,
        effective_payload=effective, validation_result=validation_result,
        content_hash=content_hash(effective),
        status="ready" if validation_result["valid"] else "draft",
        expected_revision=expected_revision,
        base_revision=_draft_revision(current_mcp),
        actor=actor,
    )
    db.record_change_event(
        "webflow_draft_generated", "info", "operations", f"Webflow draft generated for {dev_slug}",
        dev_slug=dev_slug, details={"revision": draft["revision"], "mcp_revision": generated.get("mcp_revision")},
        dedupe_key=f"webflow_draft:{dev_slug}:{draft['revision']}",
    )
    rebuild_pipeline_state(dev_slug)
    return draft


def materialize_webflow_draft(dev_slug: str, mcp_draft: dict, *,
                              actor: str = "admin", force_new: bool = False) -> dict:
    """Reuse or create the Webflow revision for one pinned MCP revision."""
    current = db.get_publication_draft(dev_slug, "webflow")
    generated = build_webflow_generated_payload(dev_slug, mcp_draft)
    overrides = (current or {}).get("overrides") or {}
    effective = _sanitize(_merge(generated, overrides))
    validation_result = validate_webflow_payload(
        dev_slug, effective, mcp_draft=mcp_draft,
        require_reviewed_link=False,
    )
    mcp_revision = _draft_revision(mcp_draft)
    if (
        current
        and not force_new
        and current.get("base_revision") == mcp_revision
        and current.get("generated_payload") == generated
        and current.get("overrides") == overrides
    ):
        current["validation"] = validation_result
        current["field_manifest"] = generated.get("field_manifest") or []
        return current
    return generate_webflow_draft(
        dev_slug, actor=actor, mcp_draft=mcp_draft,
    )


def save_webflow_draft(dev_slug: str, *, revision: int, overrides: dict,
                       actor: str = "admin") -> dict:
    current = db.get_publication_draft(dev_slug, "webflow")
    if not current:
        if revision != 0:
            raise db.RevisionConflict(0)
        current = {"revision": 0, "generated_payload": build_webflow_generated_payload(dev_slug), "overrides": {}}
    if int(revision) != int(current.get("revision") or 0):
        raise db.RevisionConflict(int(current.get("revision") or 0))
    mcp_draft = get_mcp_draft(dev_slug)
    generated = current["generated_payload"]
    overrides = _sanitize(overrides or {})
    effective = _sanitize(_merge(generated, overrides))
    validation_result = validate_webflow_payload(
        dev_slug, effective, mcp_draft=mcp_draft,
        require_reviewed_link=False,
    )
    draft = db.save_publication_draft(
        dev_slug, "webflow", generated_payload=generated, overrides=overrides,
        effective_payload=effective, validation_result=validation_result,
        content_hash=content_hash(effective),
        status="ready" if validation_result["valid"] else "draft",
        expected_revision=revision, base_revision=generated.get("mcp_revision"), actor=actor,
    )
    db.record_change_event(
        "webflow_draft_saved", "info", "operations", f"Webflow draft edited for {dev_slug}",
        dev_slug=dev_slug, details={"revision": draft["revision"]},
        dedupe_key=f"webflow_draft:{dev_slug}:{draft['revision']}",
    )
    rebuild_pipeline_state(dev_slug)
    return draft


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
    mcp_review = _mcp_draft_view(
        mcp_draft, preflight["mcp_effective"], preflight["mcp_validation"],
    )
    mcp_payload = preflight["mcp_effective"]
    mcp_validation = validate_mcp_payload(slug, mcp_payload, source_state=source_state)
    mcp_published = _published_revision(slug, "mcp")
    active_jobs = [job for job in db.list_jobs(dev_slug=slug, limit=50)
                   if job.get("status") in {"queued", "running"}]
    active_job = active_jobs[0] if active_jobs else None
    mcp_link = db.get_webflow_link(slug, webflow_service.MCP_COLLECTION)
    # A verified MCP link is the durable record that this development already
    # has an item in the MCP Webflow collection.  The publication_revisions
    # table was added later, so legacy items can have no local revision row at
    # all. Treating those rows as blocked made Operations hide every existing
    # MCP listing after the projection was introduced.
    if mcp_link and mcp_link.get("link_state") in webflow_service.REVIEWED_LINK_STATES:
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
    wf_draft = preflight["webflow_draft"]
    wf_published = _published_revision(slug, "webflow")
    wf_link = db.get_webflow_link(slug, webflow_service.PROPERTY_COLLECTION)
    wf_payload = preflight["webflow_effective"]
    wf_validation = preflight["webflow_validation"]
    if any(job.get("job_type") in {
        "publish_listing", "auto_update_listing", "publish_webflow", "property_listing_pipeline",
    } for job in active_jobs):
        wf_state = "processing"
    elif (
        wf_published and wf_draft
        and wf_published == _draft_revision(wf_draft)
        and mcp_published == _draft_revision(mcp_draft)
        and not any(
            item.get("code") not in {"mcp_publication_required", "webflow_link_required"}
            for item in wf_validation.get("blockers") or []
        )
    ):
        wf_state = "published"
    elif wf_draft and wf_validation.get("valid"):
        wf_state = "ready"
    elif wf_draft:
        wf_state = "blocked"
    elif wf_link and wf_link.get("link_state") in webflow_service.REVIEWED_LINK_STATES:
        wf_state = "linked"
    else:
        wf_state = "absent"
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
        "webflow_blocker_count": len(wf_validation.get("blockers") or []),
        "webflow_state": wf_state,
        "webflow_draft_revision": (wf_draft or {}).get("revision"),
        "webflow_published_revision": wf_published,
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
        projection_drift = conn.execute(
            """SELECT 1
               FROM webflow_development_links l
               LEFT JOIN development_pipeline_state s ON s.dev_slug=l.dev_slug
               WHERE l.collection_kind=?
                 AND l.link_state IN ('verified', 'sync_error')
                 AND COALESCE(s.webflow_state, 'absent')='absent'
               UNION ALL
               SELECT 1
                 FROM webflow_development_links l
                 LEFT JOIN development_pipeline_state s ON s.dev_slug=l.dev_slug
               WHERE l.collection_kind=?
                 AND l.link_state IN ('verified', 'sync_error')
                  AND COALESCE(s.mcp_state, 'absent') != 'published'
               UNION ALL
               SELECT 1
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
                  OR (s.webflow_state='linked'
                AND NOT EXISTS (
                    SELECT 1 FROM webflow_development_links l
                     WHERE l.dev_slug=s.dev_slug
                       AND l.collection_kind=?
                       AND l.link_state IN ('verified', 'sync_error')
                ))
              LIMIT 1""",
             (
                 webflow_service.PROPERTY_COLLECTION,
                 webflow_service.MCP_COLLECTION,
                 webflow_service.MCP_COLLECTION,
                 webflow_service.PROPERTY_COLLECTION,
             ),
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
    return state or fresh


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


def webflow_match_data(dev_slug: str, *, limit: int = 10) -> dict:
    """Discover Property Listing matches only when an operator opens a record."""
    _dev(dev_slug)
    result = webflow_service.property_listing_match_data(
        dev_slug, limit=max(1, min(int(limit), 50)),
    )
    if result.get("status") != "ok":
        result["match_state"] = result.get("status") or "unavailable"
        return result
    current = result.get("current")
    if current and current.get("name") == "Missing Property Listing":
        match_state = "stale_link"
    elif current:
        match_state = "linked"
    elif len(result.get("candidates") or []) > 1:
        match_state = "ambiguous"
    elif result.get("candidates"):
        match_state = "candidate"
    else:
        match_state = "unmatched"
    result["match_state"] = match_state
    return result


def link_webflow_candidate(dev_slug: str, item_id: str, *, replace: bool = False,
                           actor: str = "admin") -> dict:
    result = webflow_service.remap_property_listing(
        dev_slug, item_id, replace=replace, actor=actor,
    )
    db.record_change_event(
        "webflow_link_reviewed", "info", "operations",
        f"Property Listing linked for {dev_slug}", dev_slug=dev_slug,
        details={"item_id": item_id, "replace_existing": replace},
    )
    result["resumed_jobs"] = _resume_publication_match_review(
        dev_slug, item_id=item_id, decision="link", match_ready=True, actor=actor,
    )
    rebuild_pipeline_state(dev_slug)
    return result


def _resume_publication_match_review(dev_slug: str, *, item_id: str,
                                     decision: str, match_ready: bool,
                                     actor: str) -> list[dict]:
    """Resolve and resume the latest listing job paused for match review."""
    if not match_ready:
        return []
    review_job = next(
        (
            job for job in db.list_jobs(dev_slug=dev_slug, limit=100)
            if job.get("job_type") == LISTING_PUBLICATION_JOB
            and job.get("status") == "review_required"
        ),
        None,
    )
    if not review_job:
        return []
    progress = db._decode_json(review_job.get("progress_json")) or {}
    if progress.get("review_section") != "matches":
        return []

    case_id = progress.get("review_case_id")
    open_cases = db.list_review_cases(status="open", dev_slug=dev_slug, limit=100)
    if case_id and any(case.get("id") == case_id for case in open_cases):
        db.resolve_review_case(
            case_id,
            {"decision": decision, "item_id": item_id},
            resolved_by=actor,
        )
    progress["match_resolution"] = {
        "decision": decision, "item_id": item_id, "resolved_by": actor,
    }
    if not job_service.resume_review(review_job["id"], progress=progress):
        return []
    return [{"id": review_job["id"], "status": "queued"}]


def stage_webflow_listing(dev_slug: str, *, actor: str = "admin") -> dict:
    """Queue the explicit create-and-complete Property Listing pipeline."""
    _dev(dev_slug)
    reason = webflow_service.property_listing_pipeline_block_reason(dev_slug)
    if reason:
        raise ValueError(f"Property Listing pipeline is blocked: {reason}")
    job = job_service.enqueue(
        webflow_service.PROPERTY_LISTING_PIPELINE_JOB,
        dev_slug,
        requested_by=actor,
        progress={"publish": False, "pipeline": "full_property_listing"},
    )
    return {"job": job}


def decide_webflow_candidate(dev_slug: str, item_id: str, decision: str,
                             *, actor: str = "admin") -> dict:
    result = webflow_service.set_property_listing_match_decision(
        dev_slug, item_id, decision, actor=actor,
    )
    db.record_change_event(
        "webflow_match_decided", "info", "operations",
        f"Property Listing match decision for {dev_slug}: {decision}",
        dev_slug=dev_slug, details={"item_id": item_id, "decision": decision},
    )
    result["resumed_jobs"] = _resume_publication_match_review(
        dev_slug,
        item_id=item_id,
        decision=decision,
        match_ready=decision == "distinct" and result.get("match_review_ready") is True,
        actor=actor,
    )
    rebuild_pipeline_state(dev_slug)
    return result


def list_development_states(**filters) -> dict:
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
        start = (requested_page - 1) * requested_size
        return {
            "total": len(matching), "page": requested_page, "page_size": requested_size,
            "rows": matching[start:start + requested_size],
        }
    return db.list_pipeline_states(**filters)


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
        "needs_webflow": sum(1 for row in all_rows if row.get("webflow_state") in {"absent", "blocked"}),
        "webflow_ready": sum(1 for row in all_rows if row.get("webflow_state") == "ready"),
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
            "webflow_states": _counts(all_rows, "webflow_state"),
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


def _auto_link_property_items() -> list[dict]:
    """Reuse the expensive full listing read during a scanner update burst."""
    global _AUTO_LINK_ITEMS_AT, _AUTO_LINK_ITEMS
    now = time.monotonic()
    if now - _AUTO_LINK_ITEMS_AT < _AUTO_LINK_ITEMS_TTL_SECONDS:
        return _AUTO_LINK_ITEMS
    items = webflow_service._fetch_property_items()
    _AUTO_LINK_ITEMS = items
    _AUTO_LINK_ITEMS_AT = now
    return items


def _recover_exact_published_property_link(dev_slug: str, *, actor: str) -> tuple[dict | None, str | None]:
    """Recover a lost migration link only for one exact, already-live listing."""
    dev = _dev(dev_slug)
    items = _auto_link_property_items()
    item, match_error = webflow_service._property_item_match(dev, items, None)
    if match_error:
        return None, match_error
    if not item:
        return None, "no unique exact Property Listing slug/name match"
    if item.get("isArchived") or item.get("isDraft") or not item.get("lastPublished"):
        return None, "exact Property Listing exists but has not been published"

    fields = item.get("fieldData") or {}
    expected_slug = webflow_service.webflow.public_slug(dev)
    match_method = (
        "scanner_exact_slug"
        if fields.get("slug") in {expected_slug, dev_slug}
        else "scanner_exact_name"
    )
    link = webflow_service.link_existing(
        dev_slug, webflow_service.PROPERTY_COLLECTION,
        webflow_service.config.WEBFLOW_PROPERTY_COLLECTION_ID,
        item["id"], match_method=match_method, actor=actor,
    )
    db.record_change_event(
        "property_listing_link_recovered", "info", "scanner",
        f"Recovered exact Property Listing link for {dev_slug}",
        dev_slug=dev_slug,
        details={"item_id": item["id"], "match_method": match_method},
        dedupe_key=f"property_listing_link_recovered:{dev_slug}:{item['id']}",
    )
    return link, None


def queue_automatic_listing_update(dev_slug: str, *, actor: str = "scanner") -> dict:
    """Queue a source-driven update for an already-live Property Listing.

    This is intentionally separate from the first-publication action. A
    source change may refresh MCP and the linked Webflow listing, but it must
    never create or publish a new listing without the original operator gate.
    """
    _dev(dev_slug)
    if not webflow_service.property_configured():
        return {"status": "disabled", "dev_slug": dev_slug}

    link = db.get_webflow_link(dev_slug, webflow_service.PROPERTY_COLLECTION)
    if not link:
        # Migration-era catalogs can lack the local link row even when the
        # exact, already-live Property Listing is present. Recover only a
        # unique slug/name identity; ambiguous candidates remain review-gated.
        try:
            link, match_error = _recover_exact_published_property_link(
                dev_slug, actor=actor,
            )
        except Exception as exc:
            return {
                "status": "review_required", "dev_slug": dev_slug,
                "reason": str(exc),
            }
        if not link:
            status = (
                "first_publish_required"
                if match_error and "not been published" in match_error
                else "review_required"
                if match_error and "no unique exact" not in match_error
                else "unlinked"
            )
            return {
                "status": status, "dev_slug": dev_slug,
                "reason": match_error,
            }
    elif link.get("link_state") not in webflow_service.REVIEWED_LINK_STATES:
        return {
            "status": "review_required", "dev_slug": dev_slug,
            "reason": f"Property Listing link state is {link.get('link_state')}",
        }
    if not _property_listing_has_been_published(dev_slug, link):
        return {"status": "first_publish_required", "dev_slug": dev_slug}
    if not db.get_documents(dev_slug):
        return {"status": "blocked", "dev_slug": dev_slug, "reason": "no ingested MCP documents"}

    existing = db.get_active_job(AUTOMATIC_LISTING_UPDATE_JOB, dev_slug)
    if existing:
        return {"status": "already_active", "dev_slug": dev_slug, "job": existing}
    manual = db.get_active_job(LISTING_PUBLICATION_JOB, dev_slug)
    if manual:
        return {"status": "already_active", "dev_slug": dev_slug, "job": manual}
    staged = db.get_active_job(webflow_service.PROPERTY_LISTING_PIPELINE_JOB, dev_slug)
    if staged:
        return {"status": "already_active", "dev_slug": dev_slug, "job": staged}

    # Avoid queuing a no-op when a periodic sync runs without changing the
    # generated MCP payload. Legacy links without a publication revision are
    # still eligible because the source-driven caller is the change signal.
    generated = build_mcp_generated_payload(dev_slug)
    current_mcp_draft = db.get_publication_draft(dev_slug, "mcp")
    latest_mcp = db.get_latest_publication_revision(dev_slug, "mcp")
    if current_mcp_draft and current_mcp_draft.get("generated_payload") == generated:
        return {"status": "unchanged", "dev_slug": dev_slug}
    if latest_mcp and latest_mcp.get("payload") == generated:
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

    confirmation = f"{AUTOMATIC_LISTING_UPDATE_CONFIRMATION_PREFIX}{dev_slug}"
    progress = {
        "workflow": LISTING_PUBLICATION_WORKFLOW,
        "confirmation": confirmation,
        "automatic_update": True,
        "reason": "source_change",
        "stage": "queued",
        "full_republish": False,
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
        f"Automatic Webflow update queued for {dev_slug}", dev_slug=dev_slug,
        job_id=job.get("id"), details={"reason": "source_change", "mcp_revision": draft["revision"]},
        dedupe_key=f"listing_auto_update:{dev_slug}:{draft['revision']}",
    )
    return {"status": "queued", "dev_slug": dev_slug, "job": job, "action": action}


def publish_listing(dev_slug: str, *, confirmation: str | bool | None = None,
                    actor: str = "admin", full_republish: bool = False,
                    refresh_overview: bool = False,
                    refresh_neighborhood: bool = False,
                    refresh_brochure: bool = False,
                    sync_wix: bool = True) -> dict:
    """Queue the explicit MCP-to-Webflow publication workflow."""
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
            f"{'wix' if sync_wix else 'webflow-only'}:"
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


def _publish_supporting_collection_item(collection_id: str, item_id: str) -> dict:
    """Publish and verify a CMS item referenced by the live listing."""
    if not collection_id or not item_id:
        raise ValueError("a supporting collection and item are required")

    published = webflow_service._request_with_retry(
        webflow_service.requests.post,
        f"{webflow_service.webflow.API_BASE}/collections/{collection_id}/items/publish",
        headers=webflow_service.webflow._headers(),
        json={"itemIds": [item_id]}, timeout=30,
    )
    published.raise_for_status()

    live = webflow_service._request_with_retry(
        webflow_service.requests.get,
        f"{webflow_service.webflow.API_BASE}/collections/{collection_id}/items/{item_id}/live",
        headers=webflow_service.webflow._headers(), timeout=30,
    )
    live.raise_for_status()
    remote = live.json()
    if remote.get("isDraft"):
        raise RuntimeError(
            f"supporting CMS item {item_id} remained a draft after publication"
        )
    return {
        "collection_id": collection_id,
        "item_id": item_id,
        "published": True,
    }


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
        _publication_review(
            dev_slug, job, progress,
            "MCP readiness changed before publication; review the current blockers.",
            section="readiness", case_type="publication_readiness",
            evidence=mcp_validation, blockers=mcp_validation.get("blockers"),
        )
    source_mismatch = publication_snapshot.source_manifest_mismatch(
        mcp_draft.get("effective_payload") or {}, db.get_documents(dev_slug),
    )
    if source_mismatch:
        _publication_review(
            dev_slug, job, progress,
            f"The approved MCP source snapshot is no longer current: {source_mismatch}",
            section="readiness", case_type="publication_source_changed",
            evidence={"reason": source_mismatch},
        )
    _publication_checkpoint(
        job, progress, "mcp_preflight", "MCP snapshot verified for publication",
    )

    if not progress.get("mcp_publication"):
        existing = db.get_publication_revision(
            dev_slug, "mcp", draft_id=mcp_draft["id"],
            draft_revision=mcp_draft["revision"],
            content_hash=mcp_draft["content_hash"],
        )
        mcp_publication = (
            {"publication_revision": existing, "draft_revision": mcp_draft["revision"],
             "already_published": True}
            if existing else
            complete_mcp_publication(_publication_job_with_progress(
                job, {
                    **progress,
                    "draft_id": mcp_draft["id"],
                    "revision": mcp_draft["revision"],
                    "content_hash": mcp_draft["content_hash"],
                },
            ))
        )
        progress["mcp_publication"] = mcp_publication
    _publication_checkpoint(job, progress, "mcp_publish", "MCP publication verified")

    if not progress.get("property_listing"):
        _publication_checkpoint(
            job, progress, "webflow_identity", "Resolving the Property Listing identity",
        )
        result = webflow_service.run_property_listing_pipeline(
            dev_slug, actor=job.get("requested_by") or "worker",
            mcp_payload=mcp_draft.get("effective_payload") or {},
            force_full=bool(progress.get("full_republish")),
            refresh_overview=bool(progress.get("refresh_overview")),
            refresh_neighborhood=bool(progress.get("refresh_neighborhood")),
            refresh_brochure=bool(progress.get("refresh_brochure")),
        )
        if result.get("status") == "ambiguous":
            _publication_review(
                dev_slug, job, progress,
                result.get("reason") or "Multiple Property Listings need review.",
                section="matches", case_type="webflow_match_ambiguous",
                evidence=result,
            )
        if result.get("status") == "blocked":
            _publication_review(
                dev_slug, job, progress,
                result.get("reason") or "Property Listing publication is blocked.",
                section="webflow", case_type="publication_readiness",
                evidence=result,
            )
        if result.get("status") not in {"created", "updated", "unchanged"}:
            raise RuntimeError(
                result.get("reason") or "Property Listing pipeline did not complete"
            )
        progress["property_listing"] = result
    _publication_checkpoint(
        job, progress, "property_listing_stage", "Property Listing identity and staging verified",
    )

    if not progress.get("documentation_publication"):
        verification = (progress.get("property_listing") or {}).get("verification") or {}
        documentation_id = verification.get("documentation_item_id")
        if documentation_id:
            _publication_checkpoint(
                job, progress, "documentation_publish",
                "Publishing supporting listing documents",
            )
            documentation_publication = _publish_supporting_collection_item(
                os.getenv("WEBFLOW_DOCS_COLLECTION_ID"), documentation_id,
            )
            progress["documentation_publication"] = documentation_publication
            _publication_checkpoint(
                job, progress, "documentation_published",
                "Supporting listing documents ready for the live reference",
            )
        else:
            documentation_publication = {
                "published": False,
                "skipped": True,
                "reason": "no documentation item required by the staged listing",
            }
            progress["documentation_publication"] = documentation_publication

    webflow_draft = None
    if progress.get("webflow_draft_id") is not None:
        webflow_draft = db.get_publication_draft(
            dev_slug, "webflow", draft_id=progress["webflow_draft_id"],
        )
        if (
            not webflow_draft
            or webflow_draft.get("revision") != progress.get("webflow_revision")
            or webflow_draft.get("content_hash") != progress.get("webflow_content_hash")
        ):
            raise ValueError("approved Webflow draft changed before listing publication")
    if webflow_draft is None:
        webflow_draft = materialize_webflow_draft(
            dev_slug, mcp_draft, actor=job.get("requested_by") or "worker",
            force_new=bool(
                progress.get("full_republish") or progress.get("refresh_overview")
            ),
        )
        progress.update({
            "webflow_draft_id": webflow_draft["id"],
            "webflow_revision": webflow_draft["revision"],
            "webflow_content_hash": webflow_draft["content_hash"],
        })
    webflow_validation = validate_webflow_payload(
        dev_slug, webflow_draft.get("effective_payload") or {},
        mcp_draft=mcp_draft,
    )
    if not webflow_validation["valid"]:
        _publication_review(
            dev_slug, job, progress,
            "Webflow readiness needs review before publication.",
            section="webflow", case_type="publication_readiness",
            evidence=webflow_validation,
            blockers=webflow_validation.get("blockers"),
        )
    _publication_checkpoint(job, progress, "webflow_draft", "Webflow payload frozen")

    if not progress.get("webflow_publication"):
        _publication_checkpoint(
            job, progress, "webflow_write", "Writing the reviewed Webflow listing",
        )
        existing = db.get_publication_revision(
            dev_slug, "webflow", draft_id=webflow_draft["id"],
            draft_revision=webflow_draft["revision"],
            content_hash=webflow_draft["content_hash"],
        )
        webflow_result = (
            {"publication_revision": existing, "draft_revision": webflow_draft["revision"],
             "item_id": existing.get("remote_item_id"), "already_published": True}
            if existing else
            complete_webflow_publication(_publication_job_with_progress(
                job, {
                    **progress,
                    "draft_id": webflow_draft["id"],
                    "revision": webflow_draft["revision"],
                    "content_hash": webflow_draft["content_hash"],
                },
            ))
        )
        progress["webflow_publication"] = webflow_result
    _publication_checkpoint(
        job, progress, "webflow_publish", "Webflow item publication completed",
    )
    _publication_checkpoint(
        job, progress, "remote_verification", "Remote Webflow publication verified",
    )
    return _publication_checkpoint(
        job, progress, "complete", "Listing published to MCP and Webflow",
    )


def publish_mcp(dev_slug: str, *, draft_id: int, revision: int,
                payload_hash: str, actor: str = "admin") -> dict:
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
        progress={"draft_id": draft_id, "revision": revision, "content_hash": payload_hash},
    )
    return {"job": job, "draft": draft}


def publish_webflow(dev_slug: str, *, draft_id: int, revision: int,
                   payload_hash: str, confirmation, actor: str = "admin") -> dict:
    draft = db.get_publication_draft(dev_slug, "webflow", draft_id=draft_id)
    if not draft:
        raise ValueError("Webflow draft not found")
    if draft["revision"] != revision or draft["content_hash"] != payload_hash:
        raise db.RevisionConflict(draft["revision"])
    if _published_revision(dev_slug, "mcp") != draft.get("base_revision"):
        raise ValueError("Webflow draft is stale relative to the published MCP revision")
    validation_result = validate_webflow_payload(
        dev_slug, draft["effective_payload"], mcp_draft=get_mcp_draft(dev_slug),
    )
    if not validation_result["valid"]:
        raise ValueError("Webflow draft is blocked: " + "; ".join(
            item["message"] for item in validation_result["blockers"]
        ))
    job = job_service.enqueue(
        "publish_webflow", dev_slug, requested_by=actor,
        progress={"confirmation": confirmation, "draft_id": draft_id,
                  "revision": revision, "content_hash": payload_hash},
    )
    return {"job": job, "draft": draft}


def complete_mcp_publication(job: dict) -> dict:
    progress = db._decode_json(job.get("progress_json")) or {}
    draft = db.get_publication_draft(job["dev_slug"], "mcp", draft_id=progress.get("draft_id"))
    if not draft or draft.get("revision") != progress.get("revision") or draft.get("content_hash") != progress.get("content_hash"):
        raise ValueError("approved MCP draft changed before publication")
    existing = db.get_publication_revision(
        job["dev_slug"], "mcp", draft_id=draft["id"],
        draft_revision=draft["revision"], content_hash=draft["content_hash"],
    )
    if existing:
        db.update_publication_draft_status(draft["id"], "published")
        return {
            "publication_revision": existing,
            "draft_revision": draft["revision"],
            "already_published": True,
        }
    revision = db.create_publication_revision(
        job["dev_slug"], "mcp", draft_id=draft["id"], draft_revision=draft["revision"],
        content_hash=draft["content_hash"], payload=draft["effective_payload"],
        status="succeeded", requested_by=job.get("requested_by"), job_id=job["id"],
    )
    db.update_publication_draft_status(draft["id"], "published")
    db.record_change_event(
        "mcp_published", "info", "operations", f"MCP draft published for {job['dev_slug']}",
        dev_slug=job["dev_slug"], job_id=job["id"],
        details={"revision": draft["revision"]},
        dedupe_key=f"mcp_published:{job['dev_slug']}:{draft['revision']}",
    )
    # The price this approval publishes becomes a point in the development's
    # history, so a listing can show how its asking price moved (§5.6). Written
    # from the revision, never from a scan: a scan is a reading, a revision is
    # what was published.
    try:
        from . import price_history
        price_history.record(job["dev_slug"], draft["effective_payload"],
                             approved_at=revision.get("created_at") or db._now(),
                             revision_id=revision.get("id"))
    except Exception:  # noqa: BLE001 - history must not fail a publication
        log.exception("price history not recorded for %s", job["dev_slug"])
    # Consumers follow the approved facts, not the Webflow chain. This is the
    # trigger that was missing: without it nothing updates a live Wix item when
    # the catalog publishes a new revision.
    wix_sync = _queue_wix_sync_after_mcp_publish(job, revision)
    rebuild_pipeline_state(job["dev_slug"])
    return {"publication_revision": revision, "draft_revision": draft["revision"],
            "wix_sync": wix_sync}


def _queue_wix_sync_after_webflow_publish(job: dict, publication_revision: dict) -> dict:
    """Queue one Wix upsert for each verified, non-rental Webflow publication.

    Wix is a downstream integration: configuration or source-readiness blockers
    are reported in the publication result, but do not roll back or fail a
    Webflow publication that has already been verified live.
    """
    dev_slug = job.get("dev_slug")
    revision_id = publication_revision.get("id")
    if not dev_slug or not revision_id:
        return {
            "status": "not_queued",
            "reason": "verified Webflow publication revision is unavailable",
        }

    progress = db._decode_json(job.get("progress_json")) or {}
    if progress.get("sync_wix") is False:
        return {
            "status": "skipped",
            "reason": "Wix synchronization was explicitly disabled for this publication",
            "publication_revision_id": revision_id,
        }

    from . import wix_content, wix_service

    dev = _dev(dev_slug)
    mcp_draft = None
    if progress.get("mcp_draft_id") is not None:
        mcp_draft = db.get_publication_draft(
            dev_slug, "mcp", draft_id=progress["mcp_draft_id"],
        )
    if not mcp_draft:
        mcp_draft = db.get_publication_draft(dev_slug, "mcp")
    mcp_payload = (mcp_draft or {}).get("effective_payload") or {}
    source_dev = {**dev, **(mcp_payload.get("development") or {})}
    structured = mcp_payload.get("structured") or {}
    if wix_content.is_rental_listing(source_dev, structured):
        return {
            "status": "skipped",
            "reason": "rental listings are not automatically synchronized to Wix",
            "publication_revision_id": revision_id,
        }

    idempotency_key = f"wix-after-webflow:{dev_slug}:{revision_id}"
    prior = db.get_job_by_idempotency_key(idempotency_key)
    if prior and prior.get("status") in {"queued", "running", "succeeded"}:
        return {
            "status": f"already_{prior['status']}",
            "job_id": prior.get("id"),
            "publication_revision_id": revision_id,
        }

    confirmation = wix_service.confirmation_token(dev_slug)
    try:
        wix_job = job_service.enqueue(
            "sync_wix_listing", dev_slug,
            requested_by=job.get("requested_by") or "webflow-publication",
            progress={
                "confirmation": confirmation,
                "trigger": "webflow_publication",
                "webflow_publication_revision_id": revision_id,
                "webflow_item_id": publication_revision.get("remote_item_id"),
            },
            idempotency_key=idempotency_key,
        )
    except ValueError as exc:
        return {
            "status": "blocked",
            "reason": str(exc)[:500],
            "publication_revision_id": revision_id,
        }

    status = (
        "already_active"
        if wix_job.get("idempotency_key") != idempotency_key
        else "queued"
        if wix_job.get("status") == "queued"
        else wix_job.get("status") or "queued"
    )
    if status == "queued":
        db.record_change_event(
            "wix_sync_queued", "info", "operations",
            f"Wix sync queued after Webflow publication for {dev_slug}",
            dev_slug=dev_slug, job_id=wix_job.get("id"),
            details={"webflow_publication_revision_id": revision_id},
            dedupe_key=f"wix_after_webflow:{dev_slug}:{revision_id}",
        )
    return {
        "status": status,
        "job_id": wix_job.get("id"),
        "publication_revision_id": revision_id,
    }


def _queue_wix_sync_after_mcp_publish(job: dict, publication_revision: dict) -> dict:
    """Queue a Wix update when an already-linked listing's facts are published.

    The consumer half of this pipeline was starved: `sync_wix_listing` was only
    ever enqueued by a **Webflow** publication, and Webflow publishing stopped on
    2026-09-07. The catalog kept scanning hourly and nothing downstream followed,
    so a Wix item went stale while every surface reported healthy.

    An MCP publication is the honest trigger because it is the point at which a
    development's facts become the approved set a consumer may read (§5.7). The
    rules are deliberately narrow:

    - **Update only.** A development with no Wix link is not published here. The
      first publication stays the explicit operator action it was, so a batch
      cannot silently put 392 new listings live.
    - **Publication required.** The adapter refuses an unapproved development, so
      queueing before this point would only produce a guaranteed failure.
    - Identity is never recomputed: the existing `wix_links` row decides the
      target item, exactly as a manual sync does.

    Blockers are reported, never raised: a Wix integration problem must not fail
    a publication that has already been recorded.
    """
    dev_slug = job.get("dev_slug")
    revision_id = publication_revision.get("id")
    if not dev_slug or not revision_id:
        return {"status": "not_queued",
                "reason": "published MCP revision is unavailable"}

    from . import wix_content, wix_service

    link = db.get_wix_link(dev_slug)
    if not link or link.get("link_state") != "linked":
        return {"status": "skipped", "reason": "no live Wix listing to update",
                "publication_revision_id": revision_id}
    if not wix_service.is_listing_target(link):
        return {"status": "skipped",
                "reason": "linked to a retired Wix collection, not the live listings",
                "publication_revision_id": revision_id}

    payload = publication_revision.get("payload") or {}
    dev = _dev(dev_slug)
    source_dev = {**dev, **(payload.get("development") or {})}
    if wix_content.is_rental_listing(source_dev, payload.get("structured") or {}):
        return {"status": "skipped",
                "reason": "rental listings are not automatically synchronized to Wix",
                "publication_revision_id": revision_id}

    idempotency_key = f"wix-after-mcp:{dev_slug}:{revision_id}"
    prior = db.get_job_by_idempotency_key(idempotency_key)
    if prior and prior.get("status") in {"queued", "running", "succeeded"}:
        return {"status": f"already_{prior['status']}", "job_id": prior.get("id"),
                "publication_revision_id": revision_id}

    blockers = wix_service.sync_blockers(dev_slug)
    if blockers:
        return {"status": "blocked", "reason": "; ".join(blockers)[:500],
                "publication_revision_id": revision_id}

    try:
        wix_job = job_service.enqueue(
            "sync_wix_listing", dev_slug,
            requested_by=job.get("requested_by") or "mcp-publication",
            progress={
                "confirmation": wix_service.confirmation_token(dev_slug),
                "trigger": "mcp_publication",
                "mcp_publication_revision_id": revision_id,
                "wix_item_id": link.get("item_id"),
            },
            idempotency_key=idempotency_key,
        )
    except ValueError as exc:
        return {"status": "blocked", "reason": str(exc)[:500],
                "publication_revision_id": revision_id}

    status = ("already_active" if wix_job.get("idempotency_key") != idempotency_key
              else "queued" if wix_job.get("status") == "queued"
              else wix_job.get("status") or "queued")
    if status == "queued":
        db.record_change_event(
            "wix_sync_queued", "info", "operations",
            f"Wix update queued after MCP publication for {dev_slug}",
            dev_slug=dev_slug, job_id=wix_job.get("id"),
            details={"mcp_publication_revision_id": revision_id},
            dedupe_key=f"wix_after_mcp:{dev_slug}:{revision_id}",
        )
    return {"status": status, "job_id": wix_job.get("id"),
            "publication_revision_id": revision_id}


def complete_webflow_publication(job: dict) -> dict:
    progress = db._decode_json(job.get("progress_json")) or {}
    dev_slug = job["dev_slug"]
    draft = db.get_publication_draft(dev_slug, "webflow", draft_id=progress.get("draft_id"))
    if not draft or draft.get("revision") != progress.get("revision") or draft.get("content_hash") != progress.get("content_hash"):
        raise ValueError("approved Webflow draft changed before publication")
    existing = db.get_publication_revision(
        dev_slug, "webflow", draft_id=draft["id"],
        draft_revision=draft["revision"], content_hash=draft["content_hash"],
    )
    if existing:
        db.update_publication_draft_status(draft["id"], "published")
        wix_sync = _queue_wix_sync_after_webflow_publish(job, existing)
        rebuild_pipeline_state(dev_slug)
        return {
            "publication_revision": existing,
            "draft_revision": draft["revision"],
            "item_id": existing.get("remote_item_id"),
            "already_published": True,
            "wix_sync": wix_sync,
        }
    link = db.get_webflow_link(dev_slug, webflow_service.PROPERTY_COLLECTION)
    if not link or link.get("link_state") not in webflow_service.REVIEWED_LINK_STATES:
        raise ValueError("a reviewed Property Listing link is required")
    if not webflow_service.property_configured():
        raise ValueError("Property Listings integration is not configured")
    collection_id = link["collection_id"]
    item_id = link["item_id"]
    fields = {key: value for key, value in (draft["effective_payload"].get("fields") or {}).items()
              if value not in (None, "", [], {})}
    # The Property Listing pipeline has already resolved or created this item.
    # Preserve its remote identity: archived items can retain their slugs, so
    # rewriting name/slug can reject an otherwise valid content publication.
    fields.pop("name", None)
    fields.pop("slug", None)

    def require_success(response, operation: str) -> None:
        try:
            response.raise_for_status()
        except Exception as exc:
            detail = str(getattr(response, "text", "") or "").strip()
            status_code = getattr(response, "status_code", "unknown")
            if detail:
                raise RuntimeError(
                    f"{operation} failed ({status_code}): {detail[:1000]}"
                ) from exc
            raise

    response = webflow_service._request_with_retry(
        webflow_service.requests.patch,
        f"{webflow_service.webflow.API_BASE}/collections/{collection_id}/items/{item_id}",
        headers=webflow_service.webflow._headers(),
        json={"fieldData": fields}, timeout=30,
    )
    require_success(response, "Webflow listing update")
    published = webflow_service._request_with_retry(
        webflow_service.requests.post,
        f"{webflow_service.webflow.API_BASE}/collections/{collection_id}/items/publish",
        headers=webflow_service.webflow._headers(),
        json={"items": [{"id": item_id}]}, timeout=30,
    )
    require_success(published, "Webflow listing publish")
    verify = webflow_service._request_with_retry(
        webflow_service.requests.get,
        f"{webflow_service.webflow.API_BASE}/collections/{collection_id}/items/{item_id}",
        headers=webflow_service.webflow._headers(), timeout=30,
    )
    require_success(verify, "Webflow listing verification")
    remote = verify.json()
    if remote.get("isDraft"):
        raise RuntimeError("Webflow item remained a draft after publication")
    revision = db.create_publication_revision(
        dev_slug, "webflow", draft_id=draft["id"], draft_revision=draft["revision"],
        content_hash=draft["content_hash"], payload=draft["effective_payload"],
        status="succeeded", remote_item_id=item_id, requested_by=job.get("requested_by"),
        job_id=job["id"],
    )
    db.update_publication_draft_status(draft["id"], "published")
    db.record_change_event(
        "webflow_published", "info", "operations", f"Webflow draft published for {dev_slug}",
        dev_slug=dev_slug, job_id=job["id"], details={"revision": draft["revision"], "item_id": item_id},
        dedupe_key=f"webflow_published:{dev_slug}:{draft['revision']}",
    )
    wix_sync = _queue_wix_sync_after_webflow_publish(job, revision)
    rebuild_pipeline_state(dev_slug)
    return {
        "publication_revision": revision,
        "draft_revision": draft["revision"],
        "item_id": item_id,
        "wix_sync": wix_sync,
    }
