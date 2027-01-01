# -*- coding: utf-8 -*-
"""
MCP Catalog — image captioning.

Generates a short descriptive caption for each gallery image using the
configured Qwen vision model (the same model as OCR). This gives the LLM real
metadata about what each photo shows (e.g. "master bedroom", "rooftop pool",
"building exterior") instead of just a filename.

Captions are stored in the `documents.caption` column and surfaced in the
gallery payload so the LLM can describe images to the user.
"""
import hashlib
import json
import logging
import re
import time
from pathlib import Path

from . import config, db, extractor, image_data_url

log = logging.getLogger(__name__)

# Caption prompt: short, factual, category + brief description.
CAPTION_PROMPT = (
    "You are a real-estate photo captioner. Look at this image of a "
    "development in the Riviera Maya and return a SHORT caption.\n\n"
    "Return ONLY JSON with this exact schema:\n"
    "{{\n"
    "  \"category\": \"interior | exterior | amenity | floor_plan | render | other\",\n"
    "  \"caption\": \"a short 5-10 word factual description of what the image shows, e.g. 'master bedroom with king bed' or 'rooftop infinity pool'\"\n"
    "}}\n\n"
    "Rules:\n"
    "- category: interior (rooms inside), exterior (building/landscape outside), "
    "amenity (pool, gym, rooftop, spa, etc.), floor_plan (layout/blueprint), "
    "render (3D artist rendering), other.\n"
    "- caption: SHORT and factual. Describe the room/space/feature shown. "
    "Do NOT invent details not visible. Use English.\n"
    "- Do NOT include the development name or marketing fluff.\n"
    "- Keep it concise."
)

# Classification prompt: tells us what the image actually IS (not just a
# caption). Used by the scanner to tag new images with fresh_tag and
# category, so we know whether it's construction progress, a showroom,
# or a marketing shot. Also flags whether the image is actually REAL ESTATE
# (a property photo) vs. something else (a person, logo, event, document) —
# so non-real-estate images can be rejected and better ones found.
CLASSIFY_IMAGE_PROMPT = (
    "You are a real-estate image classifier. Look at this image and classify it.\n\n"
    "Return ONLY JSON with this exact schema:\n"
    "{{\n"
    "  \"category\": \"construction | showroom | interior | exterior | amenity | floor_plan | render | document | other\",\n"
    "  \"caption\": \"a short 5-10 word factual description\",\n"
    "  \"is_construction\": false,\n"
    "  \"is_showroom\": false,\n"
    "  \"is_real_estate\": true\n"
    "}}\n\n"
    "Categories:\n"
    "- construction: construction progress, obra, building site, concrete, scaffolding, incomplete structures\n"
    "- showroom: decorated model unit, furnished showroom, staged interior\n"
    "- interior: finished interior room (bedroom, living, kitchen, bathroom)\n"
    "- exterior: building facade, exterior view, landscape\n"
    "- amenity: pool, gym, spa, rooftop, garden, lobby, jacuzzi\n"
    "- floor_plan: blueprint, layout plan, architectural drawing\n"
    "- render: 3D computer render, artist impression\n"
    "- document: document, text, logo, screenshot\n"
    "- other: anything else\n\n"
    "A REAL-ESTATE photo shows the property itself: the building, a unit's "
    "interior, a pool, gym, facade, landscape, a 3D render, or a floor plan. "
    "The property is the subject of the image.\n\n"
    "Set is_real_estate=true ONLY when the property is the clear subject. "
    "Set is_construction=true if the image shows ongoing construction "
    "(scaffolding, concrete, incomplete structures). Set is_showroom=true if "
    "the image shows a staged/decorated model unit.\n\n"
    "When the subject is PEOPLE or an EVENT — a person speaking into a "
    "microphone, a presenter, an audience, a crowd, a party, a celebration, a "
    "food truck, a stage, a concert — the subject is the people/event, not the "
    "property. Classify these as category=\"other\" with is_real_estate=false.\n\n"
    "Keep caption short and factual. Return ONLY valid JSON."
)


def _vision_json(messages: list) -> dict | None:
    """Ask once; an incomplete or malformed answer may already be billed."""
    try:
        content, finish = extractor.chat_completion(
            messages=messages, model=config.IMAGE_CAPTION_MODEL,
            api_key=config.VISION_API_KEY, base_url=config.VISION_BASE_URL,
            response_format={"type": "json_object"}, timeout=180,
        )
        row = json.loads(content) if content and finish != "length" else None
        return row if isinstance(row, dict) else None
    except Exception as exc:
        log.warning("caption vision call failed: %s", exc)
        return None


def caption_image(image_path: Path) -> dict | None:
    """Caption a single image via the vision model.

    Args:
        image_path: Path to the (webp/jpg) image file.

    Returns:
        {"category": str, "caption": str} or None on failure.
    """
    if not config.VISION_API_KEY:
        log.warning("VISION_API_KEY not set — skipping image captioning")
        return None
    if not image_path.exists():
        return None

    try:
        url = image_data_url.data_url_for_path(image_path)
    except Exception as e:
        log.warning(f"Image captioning skipped for {image_path.name}: {e}")
        return None

    try:
        data = _vision_json([
            {
                "role": "user",
                "content": [
                    {"type": "text", "text": CAPTION_PROMPT},
                    {"type": "image_url", "image_url": {"url": url}},
                ],
            },
        ])
        if not data:
            return None
        return {
            "category": (data.get("category") or "other").strip(),
            "caption": (data.get("caption") or "").strip(),
        }
    except Exception as e:
        log.warning(f"Image captioning failed for {image_path.name}: {e}")
        return None


def classify_image(image_path: Path, *, raw=None) -> dict | None:
    """Classify an image via the vision model — tells us what it actually is.

    Returns the image's category (construction, showroom, interior, etc.),
    a short caption, and boolean flags for construction/showroom.

    This is used by the scanner to verify new images, rather than relying
    on keyword matching alone. Cost: ~1 vision call per image.

    Args:
        image_path: Path to the (webp/jpg) image file.

    Returns:
        {
            "category": "construction | showroom | interior | exterior | ...",
            "caption": "short factual description",
            "is_construction": bool,
            "is_showroom": bool,
        } or None on failure.
    """
    if not config.VISION_API_KEY:
        log.warning("VISION_API_KEY not set — skipping image classification")
        return None
    if not image_path.exists():
        return None

    try:
        url = (image_data_url.data_url_for_path(image_path) if raw is None
               else image_data_url.data_url_for_bytes(raw, source=str(image_path)))
    except Exception as e:
        log.warning(f"Image classification skipped for {image_path.name}: {e}")
        return None

    try:
        data = _vision_json([
            {
                "role": "user",
                "content": [
                    {"type": "text", "text": CLASSIFY_IMAGE_PROMPT},
                    {"type": "image_url", "image_url": {"url": url}},
                ],
            },
        ])
        if not data:
            return None
        return {
            "category": (data.get("category") or "other").strip(),
            "caption": (data.get("caption") or "").strip(),
            "is_construction": bool(data.get("is_construction", False)),
            "is_showroom": bool(data.get("is_showroom", False)),
            "is_real_estate": bool(data.get("is_real_estate", True)),
        }
    except Exception as e:
        log.warning(f"Image classification failed for {image_path.name}: {e}")
        return None


class _CaptionBudget:
    def __init__(self, limit):
        self.remaining = limit

    def classify(self, path, raw):
        # Empty, rejected and interrupted responses may all be billed.
        if self.remaining <= 0:
            return None
        self.remaining -= 1
        return classify_image(path, raw=raw)


def _classify_once(doc, budget, *, new_folder=None):
    from . import document_reads
    path = Path(doc["local_path"])
    if not config.VISION_API_KEY or not path.is_file() or not doc.get("md5"):
        return None
    raw = path.read_bytes()
    if not document_reads.reserve_photo(doc, hashlib.sha256(raw).hexdigest(), new_folder=new_folder):
        return None
    result = budget.classify(path, raw)
    if not result or not path.is_file() or path.read_bytes() != raw:
        return None
    return result


def _attach_caption(doc, root, result, real_estate):
    """Compare the source and write both classification fields under one lock."""
    slug = doc["dev_slug"]
    with db.transaction() as conn:
        conn.execute("BEGIN IMMEDIATE")
        live = db.get_document_by_drive_id(slug, doc["drive_file_id"])
        dev = db.get_development(slug)
        if (not dev or dev.get("drive_folder_id") != root or db.remap_pending(slug)
                or not live or not db.public_source(live)
                or any(live[k] != doc[k] for k in (
                    "id", "md5", "local_path", "caption", "caption_category", "is_real_estate"))):
            return False
        conn.execute(
            "UPDATE documents SET caption=?, caption_category=?, is_real_estate=? WHERE id=?",
            (result["caption"], result["category"], int(real_estate), live["id"]),
        )
        return True


def caption_development_images(slug: str, *, max_images: int | None = None) -> int:
    """Caption the gallery images for a development (up to the max).

    Only captions images that don't already have a caption. Returns the
    number of images newly captioned.

    Uses `classify_image` (not just `caption_image`) so each image also gets
    its `is_real_estate` verdict. Images classified as non-real-estate (a
    person speaking, an event, a logo, etc.) are FLAGGED via
    `update_document_real_estate` so they're excluded from the gallery — and
    the fallback then looks in other folders for real property photos.
    """
    if not config.IMAGE_CAPTION_ENABLED:
        return 0
    caption_limit = config.IMAGE_CAPTION_MAX if max_images is None else int(max_images)
    if caption_limit < 0:
        raise ValueError("max_images must be non-negative")

    budget = _CaptionBudget(caption_limit)
    captioned = 0
    flagged_non_re = False
    root = (db.get_development(slug) or {}).get("drive_folder_id")
    for doc in db.get_documents(slug):
        if budget.remaining <= 0:
            break
        if not db.public_source(doc):
            continue
        # Only images.
        if not doc.get("local_path") or not doc.get("local_path", "").lower().endswith(
            (".webp", ".jpg", ".jpeg", ".png")
        ):
            continue
        # If the image already has a caption that clearly describes a
        # person/event (e.g. "Man speaking into microphone at outdoor event"),
        # flag it non-real-estate WITHOUT re-calling the vision model. This
        # cleans up images captioned by older code that didn't flag them.
        if doc.get("caption") and _caption_is_non_real_estate(doc["caption"]):
            if doc.get("is_real_estate", 1) != 0:
                cached = {"caption": doc["caption"], "category": doc.get("caption_category")}
                if not _attach_caption(doc, root, cached, False):
                    continue
                flagged_non_re = True
                log.info(f"[{slug}] flagged non-real-estate (caption) {doc.get('drive_name')}")
            continue
        if (doc.get("caption") and doc.get("is_real_estate") == 0
                and is_real_estate_image({
                    "category": doc.get("caption_category"),
                    "caption": doc.get("caption"),
                    "is_real_estate": False,
                })):
            cached = {"caption": doc["caption"], "category": doc.get("caption_category")}
            if not _attach_caption(doc, root, cached, True):
                continue
            log.info(
                f"[{slug}] restored property photo from room caption "
                f"{doc.get('drive_name')}"
            )
            continue
        if doc.get("caption"):
            continue
        result = _classify_once(doc, budget=budget)
        if result:
            real_estate = is_real_estate_image(result)
            if not _attach_caption(doc, root, result, real_estate):
                continue
            captioned += 1
            log.info(f"[{slug}] captioned {doc.get('drive_name')}: {result['caption']}")
            # Flag non-real-estate images (event/person/logo) so they're
            # excluded from the gallery and trigger the better-image fallback.
            if not real_estate:
                flagged_non_re = True
                log.info(f"[{slug}] flagged non-real-estate {doc.get('drive_name')}")

    # Fallback: if any image was flagged non-real-estate (a person speaking,
    # logo, event, etc.), the folder it came from is likely the wrong one.
    # Look in OTHER folders for real property photos.
    if budget.remaining and (flagged_non_re or any(
            db.public_source(d) and d.get("is_real_estate") == 0
            for d in db.get_documents(slug))):
        added = find_better_images(slug, max_to_try=min(12, budget.remaining))
        if added:
            log.info(f"[{slug}] fallback: added {added} real-estate images from other folders")
    return captioned


# Categories that are clearly NOT a property photo — used to reject images
# that shouldn't be in the gallery (a person speaking, logo, event, etc.).
NON_REAL_ESTATE_CATEGORIES = {"document", "other"}
REAL_ESTATE_IMAGE_CATEGORIES = {
    "construction", "showroom", "interior", "exterior", "amenity",
    "floor_plan", "render",
}

# Caption keywords that strongly indicate the image is NOT a property photo —
# a person speaking/presenting, an event/party, a crowd, etc. The vision model
# is instructed to set is_real_estate=false for these, but it sometimes misses
# them (e.g. an event photo captioned "Man speaking into microphone at outdoor
# event" still comes back is_real_estate=true). This is a deterministic guard:
# if the caption clearly describes a person/event, force is_real_estate=false.
_NON_REAL_ESTATE_CAPTION_KEYWORDS = (
    "speaking", "speaker", "microphone", "presentation", "presenting",
    "event", "party", "celebration", "crowd", "audience", "stage",
    "person", "people", "man ", "woman ", "men ", "women ", "host",
    "speech", "talk", "conference", "gathering", "food truck", "band",
    "concert", "dj", "attendee", "guest", "speaker at",
)


def _caption_is_non_real_estate(caption: str) -> bool:
    """True if a caption clearly describes a person/event photo (not property)."""
    normalized = " ".join(re.findall(r"[a-z0-9]+", (caption or "").casefold()))
    return any(
        re.search(rf"\b{re.escape(keyword.strip().casefold())}\b", normalized)
        for keyword in _NON_REAL_ESTATE_CAPTION_KEYWORDS
    )


def is_real_estate_image(result: dict | None) -> bool:
    """Decide whether a vision classification is a real property photo.

    Uses the explicit `is_real_estate` flag when present, and falls back to
    the category (document/other are not property photos). Returns True when
    the result is None (unknown — don't reject on a failed call).

    A caption that clearly describes a person/event (speaking, microphone,
    party, crowd, etc.) overrides the flag — the vision model sometimes marks
    event photos as real estate, and a deterministic caption check catches it.
    """
    if result is None:
        return True
    caption = (result.get("caption") or "").strip()
    if _caption_is_non_real_estate(caption):
        return False
    category = str(result.get("category") or "").strip().casefold()
    # Qwen sometimes marks staged room photographs as is_real_estate=false
    # while classifying them as showroom/interior and describing the room in
    # the caption. That contradiction should not discard the apartment itself.
    if category in REAL_ESTATE_IMAGE_CATEGORIES and caption:
        return True
    if "is_real_estate" in result:
        return bool(result.get("is_real_estate", True))
    return category not in NON_REAL_ESTATE_CATEGORIES


def _folder_of(path: str) -> str:
    """Return the top-level folder of a Drive path ('' for root files)."""
    p = (path or "").strip("/")
    if not p:
        return ""
    return p.split("/", 1)[0]


def _attach_fallback(doc, root):
    slug = doc["dev_slug"]
    with db.transaction() as conn:
        conn.execute("BEGIN IMMEDIATE")
        dev = db.get_development(slug)
        if (not dev or dev.get("drive_folder_id") != root or db.remap_pending(slug)
                or db.get_document_by_drive_id(slug, doc["drive_file_id"])):
            return False
        db.upsert_document(doc)
        return True


def find_better_images(slug: str, max_to_try: int = 12) -> int:
    """Fallback: when a dev's gallery has non-real-estate images, the folder
    they came from is likely the WRONG folder (e.g. a 'MARKETING/VIDEOS' or
    'EVENTS' folder with a person speaking). Look in OTHER folders for real
    property photos and download/classify them.

    The initial image selection is keyword-based (filename scoring), so it can
    pick a "guy speaking" or logo image. This pass:
      1. Re-lists the Drive folder.
      2. Groups images by their top-level folder.
      3. Skips folders that already produced non-real-estate images (the
         wrong folder) and folders already fully ingested.
      4. Tries images from OTHER folders, classifying each with the vision
         model, and keeps only real-estate ones.

    Returns the number of new real-estate images added.
    """
    from . import drive, classifier, image_compressor

    dev = db.get_development(slug)
    if not dev or not dev.get("drive_folder_id"):
        return 0
    if not config.VISION_API_KEY:
        return 0

    snapshot = drive.list_folder_snapshot(dev["drive_folder_id"])
    if snapshot.status != "complete":
        log.warning(
            f"[{slug}] fallback: Drive snapshot is {snapshot.status}; skipping"
        )
        return 0
    files = snapshot.files

    # Images already in the catalog (by drive_file_id) + which folders they
    # came from. A folder that produced non-real-estate images is the WRONG
    # folder — skip it entirely and look elsewhere.
    existing_ids = set()
    bad_folders = set()
    for d in db.get_documents(slug):
        existing_ids.add(d.get("drive_file_id"))
        if d.get("is_real_estate") == 0:
            bad_folders.add(_folder_of(d.get("drive_path")))

    # Group candidate images by top-level folder.
    by_folder: dict[str, list[dict]] = {}
    for f in files:
        if f.get("id") in existing_ids:
            continue
        if not (f.get("mimeType") or "").startswith("image/"):
            continue
        if classifier.classify_file(f.get("name", ""), f.get("path", ""), f.get("mimeType", "")) == "skip":
            continue
        folder = _folder_of(f.get("path"))
        by_folder.setdefault(folder, []).append(f)

    # Prefer folders that look like marketing/photo folders (not the bad one).
    def _folder_priority(folder: str) -> int:
        if folder in bad_folders:
            return -1  # wrong folder — skip
        n = folder.lower()
        if any(k in n for k in ("foto", "photo", "render", "galeria", "gallery",
                                "marketing", "amenidad", "amenity", "interior",
                                "exterior", "unidad", "unit", "showroom")):
            return 2
        return 1

    ordered_folders = sorted(by_folder.keys(), key=_folder_priority, reverse=True)

    budget = _CaptionBudget(max_to_try)
    added = 0
    for folder in ordered_folders:
        if budget.remaining <= 0:
            break
        if folder in bad_folders:
            log.info(f"[{slug}] fallback: skipping wrong folder '{folder}' (produced non-real-estate images)")
            continue
        for f in by_folder[folder]:
            if budget.remaining <= 0:
                break
            file_id = f["id"]
            mime = f.get("mimeType", "")
            ext = Path(f.get("name", "img.jpg")).suffix.lower() or ".jpg"
            local_dir = config.STORAGE_DIR / slug / config.IMAGES_DIR_NAME / "other"
            local_path = local_dir / f"{file_id}{ext}"
            try:
                root = dev["drive_folder_id"]
                result = drive.download_file(f, local_path)
                if result is None:
                    continue
                md5 = f.get("md5Checksum")
                if not md5 or hashlib.md5(result.read_bytes()).hexdigest() != md5:
                    log.warning(f"[{slug}] fallback: downloaded bytes did not match Drive md5 for {f.get('name')}")
                    continue
                webp_path = result.with_suffix(".webp")
                compressed = image_compressor.compress_image(result, webp_path)
                if compressed is not None:
                    if compressed != result and result.exists():
                        result.unlink()
                    result = compressed
                doc = {
                    "dev_slug": slug,
                    "drive_file_id": file_id,
                    "local_path": str(result),
                    "md5": md5,
                    "doc_type": "other",
                    "modified_time": f.get("modifiedTime"),
                }
                cls = _classify_once(doc, budget=budget, new_folder=root)
                if cls is None:
                    continue
                if not is_real_estate_image(cls):
                    log.info(f"[{slug}] fallback: rejected non-real-estate {f.get('name')} (folder '{folder}')")
                    continue
                if not _attach_fallback({
                    "dev_slug": slug,
                    "drive_file_id": file_id,
                    "drive_name": f.get("name"),
                    "drive_path": f.get("path"),
                    "doc_type": "other",
                    "mime_type": mime,
                    "size_bytes": result.stat().st_size,
                    "md5": md5,
                    "modified_time": f.get("modifiedTime"),
                    "local_path": str(result),
                    "text_path": None,
                    "text_chars": 0,
                    "ocr_engine": None,
                    "fresh_tag": "construction" if (cls and cls.get("is_construction")) else None,
                    "caption": (cls or {}).get("caption"),
                    "caption_category": (cls or {}).get("category"),
                    "is_real_estate": 1,
                    "extracted_at": time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime()),
                }, root):
                    continue
                added += 1
                log.info(f"[{slug}] fallback: added real-estate image {f.get('name')} (folder '{folder}')")
            except Exception as e:
                log.warning(f"[{slug}] fallback: failed to ingest {f.get('name')}: {e}")
    return added
