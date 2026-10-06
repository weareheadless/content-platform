# -*- coding: utf-8 -*-
"""MCP-native Pulse wire: development update cards from the local catalog.

Replaces the Qdrant/``news_processor`` feed path in two stages:

* :func:`backfill_from_qdrant` copies the existing ``development_events``
  collection into ``wire_items`` once — no LLM calls, exact parity for history.
* :func:`generate_pending` turns new catalog ``change_events`` into wire items
  with **one batched LLM call per development per run**. A watermark row
  (``wire_state:event_cursor``) guarantees every event is handled once; the
  cursor never advances past the first failed group, so nothing is silently
  lost, and a re-run resumes there.

The public feed shape mirrors ``orchestrators/app.py::get_news_feed`` so the
same frontend can switch between sources with an env flag.
"""
from __future__ import annotations

import hashlib
import json
import logging
import re
import shutil
from datetime import datetime, timezone
from pathlib import Path

import requests

from . import config, db, extractor

log = logging.getLogger(__name__)

CURSOR_KEY = "event_cursor"
EVENT_SCAN_LIMIT = 500

CATEGORY_BY_DOC_TYPE = {
    "price_list": "Price",
    "availability_map": "Inventory",
    "promo": "Promo",
    "financing_plan": "Financing",
    "brochure": "General",
    "master_plan": "General",
    "technical_specs": "General",
    "finishes_list": "General",
    "developer_profile": "General",
    "other": "General",
}
FRESH_TAG_CATEGORY = {"construction": "Construction", "showroom": "Showroom"}
VALID_CATEGORIES = {
    "Price", "Inventory", "Promo", "Construction", "Financing",
    "Showroom", "General",
}
NEWSWORTHY_DOC_TYPES = {
    "price_list", "availability_map", "promo", "financing_plan",
    "brochure", "master_plan", "technical_specs", "finishes_list",
}

WIRE_PROMPT = """You write short market-update cards for a Riviera Maya real-estate
intelligence feed (Casamigo Pulse). You receive the documents that just changed
for ONE development and produce the card(s) a broker would want to see.

Development: {dev_name}
City: {city}
Today: {today}

Changed documents:
{docs}

Rules:
- Produce AT MOST one card per news category represented in the changed
  documents. Categories allowed: Price, Inventory, Promo, Construction,
  Financing, Showroom, General.
- "short_title": headline that includes the development name. Short, factual,
  no clickbait. Examples: "Maia Price List & Availability Update",
  "Nalu Sea Living Launches Friends & Family Promo".
- "twitter_copy": 2-3 sentences summarising what changed (units, discounts,
  price ranges, delivery, payment schemes) using ONLY facts present in the
  documents. Match the language of the source document (Spanish or English).
- Do not invent numbers, dates, or promises.
- If the change is not newsworthy for buyers (internal admin file, plain
  photos, duplicate), return an empty list.

Respond with JSON only:
{{"items": [{{"category": "...", "short_title": "...", "twitter_copy": "..."}}]}}"""


# ── event selection ────────────────────────────────────────────────────────

def _event_category(event: dict) -> str | None:
    """Return the news category an event maps to, or None when not newsworthy."""
    event_type = event.get("event_type") or ""
    details = event.get("details") or {}
    doc_type = details.get("doc_type")
    if event_type in {"price_list_added", "price_list_changed"}:
        return "Price"
    if event_type == "images_added":
        tag = (details.get("fresh_tag") or "").lower()
        return FRESH_TAG_CATEGORY.get(tag)
    if event_type in {"file_added", "file_changed"}:
        if doc_type in NEWSWORTHY_DOC_TYPES:
            return CATEGORY_BY_DOC_TYPE.get(doc_type) or "General"
    return None


def _group_events(events: list[dict], only_dev: str | None = None) -> list[dict]:
    """Group events per development, newest-last, with their max event id."""
    groups: dict[str, dict] = {}
    for event in events:
        slug = event.get("dev_slug")
        if not slug or (only_dev and slug != only_dev):
            continue
        group = groups.setdefault(slug, {"dev_slug": slug, "events": []})
        group["events"].append(event)
    out = []
    for group in groups.values():
        group["min_id"] = min(e["id"] for e in group["events"])
        group["max_id"] = max(e["id"] for e in group["events"])
        out.append(group)
    out.sort(key=lambda g: g["min_id"])
    return out


# ── document context ───────────────────────────────────────────────────────

def _document_text(dev_slug: str, file_id: str) -> str:
    path = config.STORAGE_DIR / dev_slug / config.TEXT_DIR_NAME / f"{file_id}.txt"
    if not path.exists():
        return ""
    try:
        text = path.read_text(encoding="utf-8", errors="ignore").strip()
    except OSError:
        return ""
    return text[: config.WIRE_MAX_TEXT_CHARS]


def _group_docs(group: dict) -> list[dict]:
    """Changed documents for a group, text-bearing and newsworthy first.

    Image-only changes are handled without an LLM (see ``_image_item``); the
    prompt context only ever gets documents that actually have text.
    """
    picks = []
    seen = set()
    for event in group["events"]:
        details = event.get("details") or {}
        file_id = details.get("file_id")
        if not file_id or file_id in seen:
            continue
        seen.add(file_id)
        document = db.get_document_by_drive_id(group["dev_slug"], file_id) or {}
        mime = str(document.get("mime_type") or "")
        picks.append({
            "file_id": file_id,
            "name": details.get("name") or document.get("drive_name") or file_id,
            "doc_type": document.get("doc_type") or details.get("doc_type") or "other",
            "mime_type": mime,
            "local_path": document.get("local_path") or "",
            "category_hint": _event_category(event),
            "text": "" if mime.startswith("image")
            else _document_text(group["dev_slug"], file_id),
        })
    picks.sort(key=lambda d: (
        0 if (d["text"] and d["category_hint"]) else
        1 if d["text"] else
        2 if d["category_hint"] else 3
    ))
    return [d for d in picks if d["text"]][: config.WIRE_MAX_DOCS_PER_DEV]


def _image_category(group: dict) -> str | None:
    """Category for the group when it only carries fresh image events."""
    for event in group["events"]:
        category = _event_category(event)
        if category in {"Construction", "Showroom"}:
            return category
    return None


def _image_item(dev: dict, group: dict, image: dict,
                category: str) -> dict:
    """Deterministic card for an image-only change; no LLM call needed."""
    name = dev.get("name") or dev["slug"]
    return {
        "source": "mcp_generator",
        "source_event_id": group["max_id"],
        "dev_slug": group["dev_slug"],
        "development_name": name,
        "city": dev.get("city") or dev.get("location"),
        "category": category,
        "short_title": f"{name}: New {category} Photos",
        "twitter_summary": f"New {category.lower()} photos published for {name}.",
        "main_image": image.get("url"),
        "image_alt": image.get("alt"),
        "property_url": _property_url(group["dev_slug"]),
        "slug": _wire_slug(group["dev_slug"], category,
                           datetime.now(timezone.utc)),
        "published_at": datetime.now(timezone.utc).isoformat(),
    }


# ── image handling ─────────────────────────────────────────────────────────

def _copy_image(dev_slug: str, document: dict) -> dict | None:
    local = Path(document.get("local_path") or "")
    if not local.exists():
        return None
    try:
        config.WIRE_IMAGE_DIR.mkdir(parents=True, exist_ok=True)
        digest = hashlib.sha1(str(local).encode("utf-8")).hexdigest()[:10]
        target = config.WIRE_IMAGE_DIR / f"{dev_slug}-{digest}{local.suffix or '.webp'}"
        if not target.exists():
            shutil.copyfile(local, target)
        return {
            "url": f"{config.WIRE_IMAGE_BASE_URL}/{target.name}",
            "alt": document.get("drive_name") or dev_slug,
        }
    except OSError:
        log.exception("wire: could not copy image %s", local)
        return None


def _copy_pdf(dev_slug: str, docs: list[dict]) -> dict | None:
    """Copy the summarised source PDF to the public documents dir.

    The Pulse reader embeds ``pdf_url`` in an iframe. An empty value must never
    reach the frontend (its URL resolver turns "" into the current page). The
    copy is deterministic so repeated runs reuse the same public file.
    """
    for document in docs:
        local = Path(document.get("local_path") or "")
        if local.suffix.lower() != ".pdf" or not local.exists():
            continue
        try:
            config.WIRE_DOC_DIR.mkdir(parents=True, exist_ok=True)
            digest = hashlib.sha1(str(local).encode("utf-8")).hexdigest()[:10]
            target = config.WIRE_DOC_DIR / f"{dev_slug}-{digest}.pdf"
            if not target.exists():
                shutil.copyfile(local, target)
            return {
                "url": f"{config.WIRE_DOC_BASE_URL}/{target.name}",
                "name": document.get("name") or target.name,
            }
        except OSError:
            log.exception("wire: could not copy pdf %s", local)
            return None
    return None


# ── listing URL from the Webflow link ──────────────────────────────────────

_WEBFLOW_SLUG_CACHE: dict[str, str] = {}


def _fetch_webflow_slug(item_id: str) -> str:
    """Read the public slug of a linked Property Listing (one API call)."""
    if not config.WEBFLOW_API_KEY or not config.WEBFLOW_PROPERTY_COLLECTION_ID:
        return ""
    try:
        response = requests.get(
            f"https://api.webflow.com/v2/collections/"
            f"{config.WEBFLOW_PROPERTY_COLLECTION_ID}/items/{item_id}",
            headers={"Authorization": f"Bearer {config.WEBFLOW_API_KEY}",
                     "accept-version": "1.0.0"},
            timeout=30,
        )
        if response.status_code != 200:
            log.warning("wire: webflow item %s lookup failed (%s)",
                        item_id, response.status_code)
            return ""
        return str(((response.json().get("fieldData") or {}).get("slug")) or "").strip()
    except Exception:
        log.exception("wire: webflow slug lookup failed for %s", item_id)
        return ""


def _property_url(dev_slug: str) -> str | None:
    """Public listing URL for a linked development, or None when unlinked."""
    link = db.get_webflow_link(dev_slug, "property_listings")
    if not link or not link.get("item_id"):
        return None
    item_id = str(link["item_id"])
    if item_id not in _WEBFLOW_SLUG_CACHE:
        _WEBFLOW_SLUG_CACHE[item_id] = _fetch_webflow_slug(item_id)
    slug = _WEBFLOW_SLUG_CACHE[item_id]
    if not slug:
        return None
    return f"{config.WIRE_PROPERTY_BASE_URL}/{slug}"


def _first_image(dev_slug: str, group: dict) -> dict | None:
    """Representative image: changed image first, then any catalog image."""
    for event in group["events"]:
        details = event.get("details") or {}
        file_id = details.get("file_id")
        if not file_id:
            continue
        document = db.get_document_by_drive_id(dev_slug, file_id) or {}
        if str(document.get("mime_type") or "").startswith("image"):
            result = _copy_image(dev_slug, document)
            if result:
                return result
    try:
        for document in db.get_documents(dev_slug):
            if str(document.get("mime_type") or "").startswith("image"):
                result = _copy_image(dev_slug, document)
                if result:
                    return result
    except Exception:
        log.exception("wire: could not list images for %s", dev_slug)
    return None


# ── LLM step ───────────────────────────────────────────────────────────────

def _parse_items(content: str | None) -> list[dict] | None:
    """JSON-parse the model answer; None means 'retry/failed'."""
    if not content:
        return None
    text = content.strip()
    if text.startswith("```"):
        text = re.sub(r"^```[a-zA-Z]*\s*", "", text)
        text = re.sub(r"\s*```$", "", text)
    try:
        data = json.loads(text)
    except json.JSONDecodeError:
        return None
    if isinstance(data, dict):
        items = data.get("items")
    elif isinstance(data, list):
        items = data
    else:
        return None
    if not isinstance(items, list):
        return None
    out = []
    for item in items:
        if not isinstance(item, dict):
            continue
        category = str(item.get("category") or "General").strip().title()
        if category not in VALID_CATEGORIES:
            category = "General"
        title = str(item.get("short_title") or "").strip()
        copy = str(item.get("twitter_copy") or "").strip()
        if not title:
            continue
        out.append({"category": category, "short_title": title, "twitter_copy": copy})
    return out


def _llm_items(dev: dict, docs: list[dict]) -> list[dict] | None:
    """One chat call for one development group. None = failure (do not skip)."""
    if not config.TEXT_API_KEY:
        log.warning("wire: TEXT_API_KEY not set")
        return None
    blocks = []
    for document in docs:
        header = f"- {document['name']} (type: {document['doc_type']})"
        if document.get("category_hint"):
            header += f" [hint: {document['category_hint']}]"
        body = document.get("text") or "(no extracted text)"
        blocks.append(f"{header}\n{body}")
    prompt = WIRE_PROMPT.format(
        dev_name=dev.get("name") or dev["slug"],
        city=dev.get("city") or dev.get("location") or "Riviera Maya",
        today=datetime.now(timezone.utc).strftime("%Y-%m-%d"),
        docs="\n\n".join(blocks),
    )
    for budget in (config.WIRE_MAX_TOKENS, config.WIRE_MAX_TOKENS * 2):
        try:
            content, finish = extractor.chat_completion(
                messages=[{"role": "user", "content": prompt}],
                model=config.TEXT_MODEL_ACTUAL,
                max_tokens=budget,
                response_format={"type": "json_object"},
                timeout=180,
                api_key=config.TEXT_API_KEY,
                base_url=config.TEXT_BASE_URL,
                extra_body={"thinking": {"type": "disabled"}} if config.TEXT_DISABLE_THINKING else None,
            )
            parsed = _parse_items(content)
            if parsed is not None:
                return parsed
            log.warning("wire: unparseable answer for %s (finish=%s, budget=%s)",
                        dev["slug"], finish, budget)
        except Exception:
            log.exception("wire: LLM call failed for %s", dev["slug"])
    return None


# ── generation ─────────────────────────────────────────────────────────────

def _wire_slug(dev_slug: str, category: str, moment: datetime) -> str:
    date = moment.strftime("%Y%m%d")
    cat = re.sub(r"[^a-z0-9]+", "-", category.lower()).strip("-")
    return f"{dev_slug}-{cat}-{date}"


def generate_pending(*, max_devs: int | None = None, only_dev: str | None = None,
                     dry_run: bool = False) -> dict:
    """Turn new change_events into wire items. Safe to re-run (watermark)."""
    if not config.WIRE_ENABLED:
        return {"status": "disabled", "hint": "set MCP_WIRE_ENABLED=true"}
    cap = max_devs if max_devs is not None else config.WIRE_MAX_DEVS_PER_RUN
    cursor = int(db.get_wire_state(CURSOR_KEY, "0") or 0)
    events = db.list_change_events(after_id=cursor, dev_slug=only_dev,
                                   limit=EVENT_SCAN_LIMIT)
    if not events:
        return {"status": "idle", "cursor": cursor,
                "llm_calls": 0, "items_created": 0}
    groups = _group_events(events)

    planned, generated, llm_calls = [], 0, 0
    llm_groups = 0
    skipped_groups = 0
    processed_upto = cursor
    stopped_on = None
    for group in groups:
        newsworthy = [e for e in group["events"] if _event_category(e)]
        if not newsworthy:
            # Nothing to say: advance past the group without an LLM call.
            if not dry_run:
                processed_upto = group["max_id"]
            skipped_groups += 1
            continue
        if llm_groups >= max(1, int(cap)):
            break
        llm_groups += 1
        dev = db.get_development(group["dev_slug"]) or {"slug": group["dev_slug"]}
        docs = _group_docs(group)
        planned.append({
            "dev_slug": group["dev_slug"],
            "events": len(group["events"]),
            "newsworthy": [e["event_type"] for e in newsworthy],
            "docs": [d["name"] for d in docs],
        })
        if dry_run:
            continue
        if not docs:
            # Image-only change: build a deterministic card (no LLM call).
            category = _image_category(group)
            image = _first_image(group["dev_slug"], group) if category else None
            if category and image:
                generated += int(db.insert_wire_item(
                    _image_item(dev, group, image, category)))
            processed_upto = group["max_id"]
            continue
        items = _llm_items(dev, docs)
        if items is None:
            stopped_on = group["dev_slug"]
            break
        llm_calls += 1
        image = _first_image(group["dev_slug"], group)
        pdf = _copy_pdf(group["dev_slug"], docs)
        property_url = _property_url(group["dev_slug"])
        moment = datetime.now(timezone.utc)
        for item in items:
            ok = db.insert_wire_item({
                "source": "mcp_generator",
                "source_event_id": group["max_id"],
                "dev_slug": group["dev_slug"],
                "development_name": dev.get("name"),
                "city": dev.get("city") or dev.get("location"),
                "category": item["category"],
                "short_title": item["short_title"],
                "twitter_summary": item["twitter_copy"],
                "main_image": (image or {}).get("url"),
                "image_alt": (image or {}).get("alt"),
                "pdf_url": (pdf or {}).get("url"),
                "property_url": property_url,
                "slug": _wire_slug(group["dev_slug"], item["category"], moment),
                "published_at": moment.isoformat(),
            })
            generated += int(ok)
        processed_upto = group["max_id"]
    if not dry_run:
        db.set_wire_state(CURSOR_KEY, processed_upto)
    return {
        "status": "dry_run" if dry_run else "ok",
        "cursor_before": cursor,
        "cursor_after": processed_upto,
        "planned": planned,
        "skipped_groups": skipped_groups,
        "llm_calls": llm_calls,
        "items_created": generated,
        "stopped_on": stopped_on,
    }


# ── repair: attach source PDFs to generated items ──────────────────────────

def repair_generated_pdfs(*, dry_run: bool = False) -> dict:
    """Attach missing source PDFs and/or listing URLs to generated items.

    Used after the 2026-10-06 fix for cards whose empty ``pdf_url`` made the
    frontend resolve "" to the current page (showing the site instead of the
    document), and to populate ``property_url`` on already-generated cards.
    No LLM calls.
    """
    candidates: dict[int, dict] = {}
    for row in db.wire_items_missing_pdf():
        candidates[row["id"]] = row
    for row in db.wire_items_missing_property_url():
        candidates[row["id"]] = row
    repaired = []
    for row in candidates.values():
        updates: dict[str, str] = {}
        if not (row.get("pdf_url") or ""):
            documents = db.get_documents(row.get("dev_slug") or "")
            docs = [
                {
                    "local_path": document.get("local_path"),
                    "name": document.get("drive_name"),
                    "doc_type": document.get("doc_type") or "other",
                }
                for document in documents
                if str(document.get("local_path") or "").lower().endswith(".pdf")
            ]
            docs.sort(key=lambda d: 0 if d["doc_type"] in ("price_list", "availability_map") else 1)
            pdf = _copy_pdf(row.get("dev_slug") or "", docs)
            if pdf:
                updates["pdf_url"] = pdf["url"]
        if not (row.get("property_url") or ""):
            url = _property_url(row.get("dev_slug") or "")
            if url:
                updates["property_url"] = url
        if not updates:
            continue
        if not dry_run:
            if updates.get("pdf_url"):
                db.update_wire_item_pdf(row["id"], updates["pdf_url"])
            if updates.get("property_url"):
                db.update_wire_item_property_url(row["id"], updates["property_url"])
        repaired.append({"id": row["id"], "dev_slug": row.get("dev_slug"), **updates})
    return {"status": "dry_run" if dry_run else "ok",
            "candidates": len(candidates), "repaired": len(repaired),
            "items": repaired}


# ── Qdrant backfill (one-time, read-only, no LLM) ──────────────────────────
def backfill_from_qdrant(*, batch: int = 256, max_items: int | None = None) -> dict:
    """Copy legacy development_events into wire_items. Idempotent."""
    import os
    url = os.getenv("QDRANT_URL")
    key = os.getenv("QDRANT_API_KEY")
    if not url or not key:
        return {"status": "no_qdrant_credentials"}
    from qdrant_client import QdrantClient

    client = QdrantClient(url=url, api_key=key, timeout=120)
    scanned = inserted = 0
    offset = None
    while True:
        points, offset = client.scroll(
            collection_name="development_events", limit=batch, offset=offset,
            with_payload=True, with_vectors=False,
        )
        if not points:
            break
        for point in points:
            scanned += 1
            payload = point.payload or {}
            dev_name = payload.get("development_name") or ""
            ok = db.insert_wire_item({
                "source": "qdrant_backfill",
                "source_point_id": str(point.id),
                "dev_slug": db.slugify(dev_name) if dev_name else None,
                "development_name": dev_name,
                "city": payload.get("city"),
                "category": (payload.get("category") or "General").strip().title(),
                "short_title": payload.get("short_title"),
                "twitter_summary": payload.get("twitter_summary"),
                "html_body": payload.get("html_body"),
                "main_image": payload.get("main_image"),
                "image_alt": payload.get("image_alt"),
                "gallery": payload.get("gallery") or [],
                "pdf_url": payload.get("pdf_url"),
                "property_url": payload.get("property_url"),
                "slug": payload.get("slug"),
                "published_at": payload.get("timestamp")
                or datetime.now(timezone.utc).isoformat(),
            })
            inserted += int(ok)
            if max_items and scanned >= max_items:
                break
        if offset is None or (max_items and scanned >= max_items):
            break
    return {"status": "ok", "scanned": scanned, "inserted": inserted,
            "skipped": scanned - inserted}


# ── public feed (shape mirrors /api/news/feed) ─────────────────────────────

def fetch_feed(*, days: int = 30, limit: int = 50,
               category: str | None = None) -> dict:
    limit = max(1, min(int(limit), 100))
    days = max(1, min(int(days), 365))
    items = db.list_wire_items(days=days, limit=limit + 1)
    if category:
        wanted = category.strip().lower()
        items = [i for i in items if (i.get("category") or "").lower() == wanted]
    has_more = len(items) > limit
    items = items[:limit]
    category_counts: dict[str, int] = {}
    for item in items:
        key = (item.get("category") or "General").strip() or "General"
        category_counts[key] = category_counts.get(key, 0) + 1
    return {
        "count": len(items),
        "development_count": len({i.get("development_name") for i in items
                                  if i.get("development_name")}),
        "days": days,
        "limit": limit,
        "has_more": has_more,
        "category_counts": category_counts,
        "items": [
            {
                "short_title": i.get("short_title") or "",
                "development_name": i.get("development_name") or "",
                "city": i.get("city") or "",
                "category": i.get("category") or "",
                "twitter_summary": i.get("twitter_summary") or "",
                "html_body": i.get("html_body") or "",
                "main_image": i.get("main_image") or "",
                "image_alt": i.get("image_alt") or "",
                "gallery": i.get("gallery") or [],
                "pdf_url": i.get("pdf_url") or "",
                "property_url": i.get("property_url") or "",
                "slug": i.get("slug") or i.get("dev_slug") or "",
                "timestamp": i.get("published_at") or "",
            }
            for i in items
        ],
    }
