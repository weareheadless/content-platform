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
import logging
from pathlib import Path

from . import config, db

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


def caption_image(image_path: Path) -> dict | None:
    """Caption a single image via the vision model.

    Args:
        image_path: Path to the (webp/jpg) image file.

    Returns:
        {"category": str, "caption": str} or None on failure.
    """
    if not config.OPENROUTER_API_KEY:
        log.warning("OPENROUTER_API_KEY not set — skipping image captioning")
        return None
    if not image_path.exists():
        return None

    from openai import OpenAI

    client = OpenAI(
        api_key=config.OPENROUTER_API_KEY,
        base_url="https://openrouter.ai/api/v1",
    )
    with open(image_path, "rb") as f:
        b64 = base64.b64encode(f.read()).decode()

    try:
        resp = client.chat.completions.create(
            model=config.IMAGE_CAPTION_MODEL,
            messages=[{
                "role": "user",
                "content": [
                    {"type": "text", "text": CAPTION_PROMPT},
                    {"type": "image_url", "image_url": {"url": f"data:image/jpeg;base64,{b64}"}},
                ],
            }],
            max_tokens=200,
            temperature=0.0,
            response_format={"type": "json_object"},
            timeout=120,
        )
        content = resp.choices[0].message.content
        if not content:
            return None
        import json
        data = json.loads(content)
        return {
            "category": (data.get("category") or "other").strip(),
            "caption": (data.get("caption") or "").strip(),
        }
    except Exception as e:
        log.warning(f"Image captioning failed for {image_path.name}: {e}")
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
