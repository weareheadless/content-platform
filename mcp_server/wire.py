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

from . import catalog, classifier, config, db, extractor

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
    name = details.get("name") or ""
    mime = str(details.get("mime_type") or "")
    if not mime:
        suffix = Path(str(name)).suffix.lower()
        if suffix == ".pdf":
            mime = "application/pdf"
        elif suffix in {".jpg", ".jpeg", ".png", ".webp", ".gif"}:
            mime = "image/" + suffix.lstrip(".")
    doc_type = details.get("doc_type")
    if not doc_type or doc_type == "other":
        inferred = classifier.classify_file(name, details.get("path") or "", mime)
        if inferred == "skip":
            return None
        doc_type = inferred
    if event_type in {"price_list_added", "price_list_changed"}:
        return "Price"
    if event_type in {"images_added", "images_changed"}:
        tag = (details.get("fresh_tag") or "").lower()
        if details.get("is_real_estate", 1) in (0, False, "false", "False"):
            return None
        return FRESH_TAG_CATEGORY.get(tag) or "General"
    if event_type in {"file_added", "file_changed"}:
        if doc_type in NEWSWORTHY_DOC_TYPES:
            return CATEGORY_BY_DOC_TYPE.get(doc_type) or "General"
        # Other PDF/image documents are still publicly useful source material
        # when the scanner actually persisted them. Keep the summary generic;
        # do not infer price or availability facts from the filename alone.
        if (doc_type == "other" and
                (mime == "application/pdf" or mime.startswith("image/"))):
            if mime.startswith("image/") and details.get("is_real_estate", 1) in (0, False, "false", "False"):
                return None
            return "General"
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
    """Changed, persisted source documents for a group, including textless PDFs.

    Text-bearing items are sorted first for the LLM. Textless documents remain
    in the result so the deterministic fallback can still expose their public
    source file rather than silently consuming the change event.
    """
    picks = []
    seen = set()
    for event in group["events"]:
        details = event.get("details") or {}
        category_hint = _event_category(event)
        if not category_hint:
            continue
        file_id = details.get("file_id")
        if not file_id or file_id in seen:
            continue
        seen.add(file_id)
        document = db.get_document_by_drive_id(group["dev_slug"], file_id) or {}
        if not document.get("publicly_shareable", 1):
            continue
        mime = str(document.get("mime_type") or "")
        name = details.get("name") or document.get("drive_name") or file_id
        doc_type = document.get("doc_type") or details.get("doc_type") or "other"
        if doc_type == "other":
            inferred = classifier.classify_file(
                name, document.get("drive_path") or details.get("path") or "", mime,
            )
            if inferred == "skip":
                continue
            doc_type = inferred
        picks.append({
            "file_id": file_id,
            "event_id": event.get("id"),
            "name": name,
            "doc_type": doc_type,
            "mime_type": mime,
            "local_path": document.get("local_path") or "",
            "category_hint": category_hint,
            "fresh_tag": document.get("fresh_tag") or details.get("fresh_tag"),
            "caption": document.get("caption") or "",
            "caption_category": document.get("caption_category") or details.get("caption_category"),
            "is_real_estate": document.get("is_real_estate", details.get("is_real_estate", 1)),
            "event_type": event.get("event_type"),
            "text": "" if mime.lower().startswith("image/")
            else _document_text(group["dev_slug"], file_id),
        })
    picks.sort(key=lambda d: (
        0 if (d["text"] and d["category_hint"]) else
        1 if d["text"] else
        2 if d["category_hint"] else 3
    ))
    return picks


def _image_category(group: dict) -> str | None:
    """Category for the group when it only carries fresh image events."""
    categories = {
        _event_category(event) for event in group["events"]
        if event.get("event_type") in {"images_added", "images_changed"}
        or str((event.get("details") or {}).get("mime_type") or "").lower().startswith("image/")
    }
    for category in ("Construction", "Showroom", "General"):
        if category in categories:
            return category
    return None


def _image_item(dev: dict, group: dict, gallery: list[dict],
                category: str) -> dict:
    """Deterministic card for an image-only change; no LLM call needed."""
    name = dev.get("name") or dev["slug"]
    image = gallery[0] if gallery else {}
    return {
        "source": "mcp_generator",
        "source_event_id": _source_event_id(group, category),
        "dev_slug": group["dev_slug"],
        "development_name": name,
        "city": dev.get("city") or dev.get("location"),
        "category": category,
        "short_title": f"{name}: New {category} Photos",
        "twitter_summary": f"New {category.lower()} photos published for {name}.",
        "main_image": image.get("url"),
        "image_alt": image.get("alt"),
        "gallery": gallery,
        "property_url": _property_url(group["dev_slug"]),
        "slug": _wire_slug(group["dev_slug"], category,
                           datetime.now(timezone.utc)),
        "published_at": datetime.now(timezone.utc).isoformat(),
    }


# ── image handling ─────────────────────────────────────────────────────────

def _copy_image(dev_slug: str, document: dict, *, dry_run: bool = False) -> dict | None:
    local = Path(document.get("local_path") or "")
    if not local.is_file():
        return None
    try:
        digest = hashlib.sha1(str(local).encode("utf-8")).hexdigest()[:10]
        target = config.WIRE_IMAGE_DIR / f"{dev_slug}-{digest}{local.suffix or '.webp'}"
        if not dry_run:
            config.WIRE_IMAGE_DIR.mkdir(parents=True, exist_ok=True)
        if not dry_run and not target.exists():
            shutil.copyfile(local, target)
        return {
            "url": f"{config.WIRE_IMAGE_BASE_URL}/{target.name}",
            "alt": document.get("drive_name") or dev_slug,
        }
    except OSError:
        log.exception("wire: could not copy image %s", local)
        return None


def _copy_gallery(dev_slug: str, group: dict, *, category: str | None = None,
                  limit: int = 8, dry_run: bool = False) -> list[dict]:
    """Copy a bounded, deduplicated gallery of relevant source photos."""
    changed_image_ids = [
        str((event.get("details") or {}).get("file_id"))
        for event in group.get("events", [])
        if ((event.get("event_type") in {"images_added", "images_changed"})
            or str((event.get("details") or {}).get("mime_type") or "").lower().startswith("image/"))
        and (event.get("details") or {}).get("file_id")
    ]
    documents = {}
    for file_id in changed_image_ids:
        document = db.get_document_by_drive_id(dev_slug, file_id)
        if document and document.get("publicly_shareable", 1):
            documents[str(file_id)] = document
    try:
        for document in db.get_documents(dev_slug):
            if not document.get("publicly_shareable", 1):
                continue
            if str(document.get("mime_type") or "").lower().startswith("image/"):
                key = str(document.get("drive_file_id") or document.get("local_path") or "")
                documents.setdefault(key, document)
    except Exception:
        log.exception("wire: could not list gallery images for %s", dev_slug)

    changed_ids = set(changed_image_ids)
    ordered = sorted(
        documents.items(),
        key=lambda item: (0 if item[0] in changed_ids else 1, item[0]),
    )
    gallery, seen_urls = [], set()
    for key, document in ordered:
        if not str(document.get("mime_type") or "").lower().startswith("image/"):
            continue
        if document.get("is_real_estate") == 0:
            continue
        fresh_tag = str(document.get("fresh_tag") or "").lower()
        if category == "Construction":
            if fresh_tag != "construction" and key not in changed_ids:
                continue
        elif category == "Showroom":
            if fresh_tag != "showroom" and key not in changed_ids:
                continue
        else:
            if not catalog.is_marketing_image(document):
                continue
            if document.get("doc_type") in NEWSWORTHY_DOC_TYPES:
                continue
        copied = _copy_image(dev_slug, document, dry_run=dry_run)
        if not copied or copied.get("url") in seen_urls:
            continue
        seen_urls.add(copied["url"])
        gallery.append(copied)
        if len(gallery) >= max(1, min(int(limit), 8)):
            break
    return gallery


def _copy_pdf(dev_slug: str, docs: list[dict], *, dry_run: bool = False) -> dict | None:
    """Copy the summarised source PDF to the public documents dir.

    The Pulse reader embeds ``pdf_url`` in an iframe. An empty value must never
    reach the frontend (its URL resolver turns "" into the current page). The
    copy is deterministic so repeated runs reuse the same public file.
    """
    for document in docs:
        local = Path(document.get("local_path") or "")
        if local.suffix.lower() != ".pdf" or not local.is_file():
            continue
        try:
            digest = hashlib.sha1(str(local).encode("utf-8")).hexdigest()[:10]
            target = config.WIRE_DOC_DIR / f"{dev_slug}-{digest}.pdf"
            if not dry_run:
                config.WIRE_DOC_DIR.mkdir(parents=True, exist_ok=True)
            if not dry_run and not target.exists():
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
    gallery = _copy_gallery(dev_slug, group, category="General", limit=1)
    return gallery[0] if gallery else None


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
    seen_categories = set()
    for item in items:
        if not isinstance(item, dict):
            continue
        category = str(item.get("category") or "General").strip().title()
        if category not in VALID_CATEGORIES:
            category = "General"
        if category in seen_categories:
            continue
        title = str(item.get("short_title") or "").strip()
        copy = str(item.get("twitter_copy") or "").strip()
        if not title:
            continue
        out.append({"category": category, "short_title": title, "twitter_copy": copy})
        seen_categories.add(category)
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


def _source_event_id(group: dict, category: str) -> int:
    matching = [
        int(event["id"])
        for event in group.get("events", [])
        if _event_category(event) == category and event.get("id") is not None
    ]
    return max(matching) if matching else int(group["max_id"])


def _metadata_only_items(dev: dict, docs: list[dict]) -> list[dict]:
    """Create factual cards for persisted documents whose text could not be read."""
    labels = {
        "price_list": "price list",
        "availability_map": "availability map",
        "promo": "promotion",
        "financing_plan": "financing plan",
        "brochure": "brochure",
        "master_plan": "master plan",
        "technical_specs": "technical specifications",
        "finishes_list": "finishes list",
        "developer_profile": "developer profile",
        "other": "source document",
    }
    name = dev.get("name") or dev.get("slug") or "Development"
    items_by_category = {}
    for doc in docs:
        if str(doc.get("mime_type") or "").lower().startswith("image/"):
            continue
        category = doc.get("category_hint")
        if category not in VALID_CATEGORIES:
            continue
        label = labels.get(doc.get("doc_type"), "source document")
        changed = doc.get("event_type") in {"file_changed", "price_list_changed"}
        action = "updated" if changed else "added"
        article = "An updated" if changed else "A new"
        if category == "Price":
            summary = f"{article} price-list document is available for {name}. Open the source PDF for current pricing details."
            title = f"{name} Price List Update" if changed else f"{name} Price List Added"
        elif category == "Inventory":
            summary = f"{article} availability document is available for {name}. Open the source document for unit details."
            title = f"{name} Availability Update" if changed else f"{name} Availability Document Added"
        else:
            summary = f"{article} {label} is available for {name}. Open the source document for details."
            title = f"{name}: {label.title()} Update" if changed else f"{name}: New {label.title()}"
        items_by_category.setdefault(category, {
            "category": category,
            "short_title": title,
            "twitter_copy": summary,
        })
    return list(items_by_category.values())


def _missing_event_sources(group: dict, events: list[dict]) -> list[str]:
    missing = []
    for event in events:
        details = event.get("details") or {}
        file_id = details.get("file_id")
        if file_id and not db.get_document_by_drive_id(group["dev_slug"], file_id):
            missing.append(str(file_id))
    return missing


def _category_docs(docs: list[dict], category: str) -> list[dict]:
    non_images = [d for d in docs if not str(d.get("mime_type") or "").lower().startswith("image/")]
    exact = [d for d in non_images if d.get("category_hint") == category]
    if exact:
        return exact
    categories = {d.get("category_hint") for d in non_images if d.get("category_hint")}
    return non_images if len(categories) == 1 else []


def repair_missing_photo_cards(*, dry_run: bool = False, lookback_events: int = 500) -> list[dict]:
    """Backfill construction/showroom cards for image events already past cursor."""
    latest = db.get_latest_change_event()
    if not latest:
        return []
    latest_id = int(latest.get("id") or 0)
    events = db.list_change_events(
        after_id=max(0, latest_id - max(1, int(lookback_events))),
        limit=max(1, min(int(lookback_events), 500)),
    )
    created = []
    for group in _group_events(events):
        dev = db.get_development(group["dev_slug"]) or {"slug": group["dev_slug"]}
        for category in ("Construction", "Showroom"):
            category_events = [
                event for event in group["events"]
                if _event_category(event) == category
                and event.get("event_type") in {"images_added", "images_changed"}
            ]
            if not category_events:
                continue
            source_event_id = max(int(event["id"]) for event in category_events)
            existing = db.get_conn().execute(
                "SELECT id FROM wire_items WHERE source='mcp_generator' "
                "AND source_event_id=? AND category=? LIMIT 1",
                (source_event_id, category),
            ).fetchone()
            if existing:
                continue
            gallery = _copy_gallery(
                group["dev_slug"], group, category=category, dry_run=dry_run,
            )
            if not gallery:
                continue
            card = _image_item(dev, group, gallery, category)
            inserted = True if dry_run else db.insert_wire_item(card)
            if not inserted:
                continue
            created.append({
                "dev_slug": group["dev_slug"],
                "category": category,
                "source_event_id": source_event_id,
                "gallery_count": len(gallery),
            })
    return created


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
        missing_sources = _missing_event_sources(group, newsworthy)
        planned.append({
            "dev_slug": group["dev_slug"],
            "events": len(group["events"]),
            "newsworthy": [e["event_type"] for e in newsworthy],
            "docs": [d["name"] for d in docs],
            "missing_sources": missing_sources,
        })
        if dry_run:
            continue
        if missing_sources:
            # The scanner can observe a Drive file before the download/upsert
            # finishes. Do not consume that event: the cursor will resume here
            # after ingestion so the document/photo is not permanently lost.
            log.warning("wire: holding cursor at %s; source files are not ingested: %s",
                        group["dev_slug"], missing_sources[:8])
            stopped_on = group["dev_slug"]
            break

        if not docs and any(
                not (event.get("details") or {}).get("file_id")
                for event in newsworthy):
            log.warning("wire: holding cursor at %s; newsworthy event has no source file ID",
                        group["dev_slug"])
            stopped_on = group["dev_slug"]
            break

        document_docs = [
            doc for doc in docs
            if not str(doc.get("mime_type") or "").lower().startswith("image/")
        ]
        text_docs = [doc for doc in document_docs if doc.get("text")]
        if not document_docs:
            # Image-only change: build a deterministic card (no LLM call).
            category = _image_category(group)
            gallery = _copy_gallery(group["dev_slug"], group, category=category) if category else []
            if category and gallery:
                generated += int(db.insert_wire_item(
                    _image_item(dev, group, gallery, category)))
            elif category:
                log.warning("wire: holding cursor at %s; image event has no accessible gallery",
                            group["dev_slug"])
                stopped_on = group["dev_slug"]
                break
            processed_upto = group["max_id"]
            continue

        if text_docs:
            # Limit prompt context, not the source/attachment set. Every
            # changed document remains available for deterministic fallback
            # and PDF linking even when the LLM context budget is reached.
            items = _llm_items(
                dev, text_docs[: config.WIRE_MAX_DOCS_PER_DEV],
            )
            if items is None:
                stopped_on = group["dev_slug"]
                break
            llm_calls += 1
        else:
            items = []
        document_categories = {
            doc.get("category_hint") for doc in document_docs
            if doc.get("category_hint")
        }
        items = [item for item in items if item.get("category") in document_categories]
        fallback_items = _metadata_only_items(dev, docs)
        represented = {item.get("category") for item in items}
        items.extend(item for item in fallback_items
                     if item.get("category") not in represented)
        if not items:
            # A persisted image file with no text can still make a factual
            # photo card; an unclassified non-image is intentionally not
            # promoted to news without a safe category.
            category = _image_category(group)
            gallery = _copy_gallery(group["dev_slug"], group, category=category) if category else []
            if category and gallery:
                generated += int(db.insert_wire_item(
                    _image_item(dev, group, gallery, category)))
                processed_upto = group["max_id"]
                continue
            if category:
                stopped_on = group["dev_slug"]
                break
            processed_upto = group["max_id"]
            skipped_groups += 1
            continue

        property_url = _property_url(group["dev_slug"])
        moment = datetime.now(timezone.utc)
        for item in items:
            category_docs = _category_docs(docs, item["category"])
            pdf_source = next((
                doc for doc in category_docs
                if str(doc.get("mime_type") or "").lower() == "application/pdf"
                or str(doc.get("local_path") or "").lower().endswith(".pdf")
            ), None)
            pdf = _copy_pdf(group["dev_slug"], category_docs)
            pdf_sources = [
                doc for doc in category_docs
                if (str(doc.get("mime_type") or "").lower() == "application/pdf"
                    or str(doc.get("local_path") or "").lower().endswith(".pdf"))
            ]
            if pdf_sources and not pdf:
                log.warning("wire: holding cursor at %s; could not publish a source PDF",
                            group["dev_slug"])
                stopped_on = group["dev_slug"]
                break
            gallery = _copy_gallery(
                group["dev_slug"], group, category=item["category"],
            )
            image = gallery[0] if gallery else None
            ok = db.insert_wire_item({
                "source": "mcp_generator",
                "source_event_id": (
                    int(pdf_source["event_id"])
                    if pdf_source and pdf_source.get("event_id") is not None
                    else _source_event_id(group, item["category"])
                ),
                "dev_slug": group["dev_slug"],
                "development_name": dev.get("name"),
                "city": dev.get("city") or dev.get("location"),
                "category": item["category"],
                "short_title": item["short_title"],
                "twitter_summary": item["twitter_copy"],
                "main_image": (image or {}).get("url"),
                "image_alt": (image or {}).get("alt"),
                "gallery": gallery,
                "pdf_url": (pdf or {}).get("url"),
                "property_url": property_url,
                "slug": _wire_slug(group["dev_slug"], item["category"], moment),
                "published_at": moment.isoformat(),
            })
            generated += int(ok)
        photo_category = _image_category(group)
        has_tagged_photo_update = (
            photo_category in {"Construction", "Showroom"}
            and any(
                _event_category(event) == photo_category
                for event in group["events"]
            )
        )
        if not stopped_on and has_tagged_photo_update:
            photo_gallery = _copy_gallery(
                group["dev_slug"], group, category=photo_category,
            )
            if not photo_gallery:
                log.warning("wire: holding cursor at %s; tagged photo update has no accessible gallery",
                            group["dev_slug"])
                stopped_on = group["dev_slug"]
            else:
                generated += int(db.insert_wire_item(
                    _image_item(dev, group, photo_gallery, photo_category)))
        if stopped_on:
            break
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
    """Repair missing public PDFs, listing URLs, and galleries on generated items.

    Used after the 2026-10-06 fix for cards whose empty ``pdf_url`` made the
    frontend resolve "" to the current page (showing the site instead of the
    document), and to populate ``property_url`` and photo galleries on existing
    cards. It only attaches the exact source document referenced by the event;
    it never substitutes an unrelated PDF. No LLM calls.
    """
    candidates: dict[int, dict] = {}
    for row in db.wire_items_missing_pdf():
        candidates[row["id"]] = row
    for row in db.wire_items_missing_property_url():
        candidates[row["id"]] = row
    for row in db.wire_items_missing_gallery():
        candidates[row["id"]] = row
    repaired = []
    for row in candidates.values():
        updates: dict[str, object] = {}
        source_event = None
        event_id = row.get("source_event_id")
        if event_id:
            event_rows = db.list_change_events(after_id=int(event_id) - 1, limit=1)
            if event_rows and int(event_rows[0].get("id") or 0) == int(event_id):
                source_event = event_rows[0]
        event_details = (source_event or {}).get("details") or {}
        source_doc = None
        source_file_id = event_details.get("file_id")
        if source_file_id:
            source_doc = db.get_document_by_drive_id(row.get("dev_slug") or "", source_file_id)
        if not (row.get("pdf_url") or ""):
            exact_pdf = []
            if source_doc and str(source_doc.get("local_path") or "").lower().endswith(".pdf"):
                exact_pdf = [{
                    "local_path": source_doc.get("local_path"),
                    "name": source_doc.get("drive_name"),
                    "doc_type": source_doc.get("doc_type") or "other",
                }]
            pdf = _copy_pdf(row.get("dev_slug") or "", exact_pdf, dry_run=dry_run)
            if pdf:
                updates["pdf_url"] = pdf["url"]
        if not (row.get("property_url") or ""):
            url = _property_url(row.get("dev_slug") or "")
            if url:
                updates["property_url"] = url
        if not (row.get("gallery_json") or "") or row.get("gallery_json") == "[]":
            group = {
                "dev_slug": row.get("dev_slug") or "",
                "events": [source_event] if source_event else [],
            }
            gallery = _copy_gallery(
                row.get("dev_slug") or "", group,
                category=row.get("category") or "General", dry_run=dry_run,
            )
            if gallery:
                updates["gallery"] = gallery
                updates["main_image"] = gallery[0].get("url") or ""
                updates["image_alt"] = gallery[0].get("alt") or ""
        if not updates:
            continue
        if not dry_run:
            if updates.get("pdf_url"):
                db.update_wire_item_pdf(row["id"], updates["pdf_url"])
            if updates.get("property_url"):
                db.update_wire_item_property_url(row["id"], updates["property_url"])
            if updates.get("gallery"):
                db.update_wire_item_gallery(
                    row["id"], updates["gallery"],
                    main_image=updates.get("main_image"),
                    image_alt=updates.get("image_alt"),
                )
        repaired.append({"id": row["id"], "dev_slug": row.get("dev_slug"), **updates})
    photo_cards = repair_missing_photo_cards(dry_run=dry_run)
    return {"status": "dry_run" if dry_run else "ok",
            "candidates": len(candidates), "repaired": len(repaired),
            "photo_cards_created": len(photo_cards),
            "photo_cards": photo_cards,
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
