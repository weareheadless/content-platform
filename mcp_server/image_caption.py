# -*- coding: utf-8 -*-
"""
MCP Catalog — image captioning.

Generates a short descriptive caption for each gallery image using the
OpenRouter vision model (same model as Zerox OCR). This gives the LLM real
metadata about what each photo shows (e.g. "master bedroom", "rooftop pool",
"building exterior") instead of just a filename.

Captions are stored in the `documents.caption` column and surfaced in the
gallery payload so the LLM can describe images to the user.
"""
import base64
import json
import logging
from pathlib import Path

from . import config, db, extractor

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
# or a marketing shot.
CLASSIFY_IMAGE_PROMPT = (
    "You are a real-estate image classifier. Look at this image and classify it.\n\n"
    "Return ONLY JSON with this exact schema:\n"
    "{{\n"
    "  \"category\": \"construction | showroom | interior | exterior | amenity | floor_plan | render | document | other\",\n"
    "  \"caption\": \"a short 5-10 word factual description\",\n"
    "  \"is_construction\": false,\n"
    "  \"is_showroom\": false\n"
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
    "Set is_construction=true if the image shows ongoing construction (scaffolding, concrete, incomplete structures).\n"
    "Set is_showroom=true if the image shows a staged/decorated model unit.\n"
    "Keep caption short and factual. Return ONLY valid JSON."
)


def _vision_json(messages: list) -> dict | None:
    """Call the vision model for a small JSON answer, with budget escalation.

    The Entrim vision model (Qwen3.6-27B) is a reasoning model that burns its
    output budget on chain-of-thought — with a small max_tokens it hits
    finish='length' with EMPTY content (the JSON never appears). We use a high
    floor (IMAGE_CAPTION_MAX_TOKENS, 8000 by default) and escalate 2x on
    empty+length, so captions never silently fail just because the model
    reasoned too long (and larger/denser images get margin).
    """
    for budget in (config.IMAGE_CAPTION_MAX_TOKENS,
                   config.IMAGE_CAPTION_MAX_TOKENS * 2):
        try:
            content, finish = extractor.chat_completion(
                messages=messages,
                model=config.IMAGE_CAPTION_MODEL,
                max_tokens=budget,
                response_format={"type": "json_object"},
                timeout=180,
                api_key=config.VISION_API_KEY,
                base_url=config.VISION_BASE_URL,
            )
            if not content:
                if finish == "length":
                    # Reasoning overflow — retry with a bigger budget.
                    log.warning(
                        f"caption vision returned empty (finish=length), "
                        f"retrying with budget {budget * 2}"
                    )
                    continue
                return None
            return json.loads(content)
        except json.JSONDecodeError:
            log.warning("caption vision returned malformed JSON — retrying")
            continue
        except Exception as e:
            log.warning(f"caption vision call failed: {e}")
            return None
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

    with open(image_path, "rb") as f:
        b64 = base64.b64encode(f.read()).decode()

    try:
        data = _vision_json([
            {
                "role": "user",
                "content": [
                    {"type": "text", "text": CAPTION_PROMPT},
                    {"type": "image_url", "image_url": {"url": f"data:image/jpeg;base64,{b64}"}},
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


def classify_image(image_path: Path) -> dict | None:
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

    with open(image_path, "rb") as f:
        b64 = base64.b64encode(f.read()).decode()

    try:
        data = _vision_json([
            {
                "role": "user",
                "content": [
                    {"type": "text", "text": CLASSIFY_IMAGE_PROMPT},
                    {"type": "image_url", "image_url": {"url": f"data:image/jpeg;base64,{b64}"}},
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
        }
    except Exception as e:
        log.warning(f"Image classification failed for {image_path.name}: {e}")
        return None


def caption_development_images(slug: str) -> int:
    """Caption the gallery images for a development (up to the max).

    Only captions images that don't already have a caption. Returns the
    number of images newly captioned.
    """
    if not config.IMAGE_CAPTION_ENABLED:
        return 0

    captioned = 0
    for doc in db.get_documents(slug):
        if captioned >= config.IMAGE_CAPTION_MAX:
            break
        # Only images, and only those without a caption yet.
        if not doc.get("local_path") or not doc.get("local_path", "").lower().endswith(
            (".webp", ".jpg", ".jpeg", ".png")
        ):
            continue
        if doc.get("caption"):
            continue
        result = caption_image(Path(doc["local_path"]))
        if result:
            db.update_document_caption(
                slug, doc["drive_file_id"], result["category"], result["caption"]
            )
            captioned += 1
            log.info(f"[{slug}] captioned {doc.get('drive_name')}: {result['caption']}")
    return captioned
