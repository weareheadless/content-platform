"""
lib/llm_utils.py — Unified LLM interface via OpenRouter.

All LLM calls across the codebase route through this module.
- Text generation → deepseek/deepseek-v4.1-flash-1017 (or $LLM_TEXT_MODEL)
- Vision/multimodal → qwen/qwen3.7-plus       (or $LLM_VISION_MODEL)
- Embeddings → Together.ai or OpenAI (unchanged)
"""

import logging
import os
import time
import json
import requests
import base64
from io import BytesIO
from dotenv import load_dotenv
from PIL import Image

load_dotenv()

logger = logging.getLogger(__name__)

# ── Configuration ─────────────────────────────────────────────────────────
OPENROUTER_API_KEY = os.getenv("OPENROUTER_API_KEY")
TEXT_MODEL = os.getenv("LLM_TEXT_MODEL", "deepseek/deepseek-v4.1-flash-1017")
VISION_MODEL = os.getenv("LLM_VISION_MODEL", "qwen/qwen3.7-plus")
TOGETHER_API_KEY = os.getenv("TOGETHER_API_KEY")
OPENAI_API_KEY = os.getenv("OPENAI_API_KEY")

# ── OpenRouter client (lazy init) ────────────────────────────────────────
_openrouter_client = None


def _get_client():
    global _openrouter_client
    if _openrouter_client is None:
        from openai import OpenAI
        if not OPENROUTER_API_KEY:
            raise RuntimeError("OPENROUTER_API_KEY not set in .env")
        _openrouter_client = OpenAI(
            api_key=OPENROUTER_API_KEY,
            base_url="https://openrouter.ai/api/v1",
            default_headers={
                "HTTP-Referer": "https://casamigo.net",
                "X-Title": "REAI Pipeline",
            }
        )
    return _openrouter_client


# ── Public API ───────────────────────────────────────────────────────────

def call_llm_with_retry(
    prompt: str,
    max_tokens: int,
    model: str = "",
    json_mode: bool = False,
    max_retries: int = 3,
    delay: int = 5,
) -> str | None:
    """Call an LLM via OpenRouter with retry logic.

    If *model* is empty or is one of the old unqualified aliases, the default
    ``TEXT_MODEL`` is used. Fully qualified provider/model IDs remain explicit.
    """
    normalized_model = (model or "").strip().lower()
    legacy_alias = normalized_model in {"gemini", "together", "llama"} or normalized_model.startswith(
        ("gemini-", "together-", "llama-")
    )
    actual = TEXT_MODEL if (not normalized_model or legacy_alias) else model
    client = _get_client()

    kwargs = {
        "model": actual,
        "messages": [{"role": "user", "content": prompt}],
        "max_tokens": max_tokens,
        "temperature": 0.4,
        "timeout": 180,
    }
    if json_mode:
        kwargs["response_format"] = {"type": "json_object"}

    for attempt in range(max_retries):
        try:
            completion = client.chat.completions.create(**kwargs)
            content = completion.choices[0].message.content
            return content.strip() if content else None
        except Exception as e:
            logger.warning("OpenRouter call failed (attempt %d/%d): %s", attempt + 1, max_retries, e)
            if attempt < max_retries - 1:
                time.sleep(delay)
    return None


def call_vision_agent(
    prompt: str,
    images: list | None = None,
    max_tokens: int = 2048,
    model: str = "",
) -> str:
    """Send a text prompt + images to a vision model via OpenRouter.

    *images* can be:
    - a list of dicts with ``srcset.default`` keys (downloaded from URLs)
    - a list of raw ``bytes`` (already-loaded images)
    """
    actual_model = model or VISION_MODEL
    client = _get_client()

    content: list[dict] = [{"type": "text", "text": prompt}]
    image_count = 0

    for img_data in (images or [])[:5]:
        try:
            if isinstance(img_data, bytes):
                raw = img_data
            elif isinstance(img_data, dict):
                url = img_data.get("srcset", {}).get("default") or img_data.get("url", "")
                if not url:
                    continue
                resp = requests.get(url, stream=True, timeout=20)
                resp.raise_for_status()
                raw = resp.content
            else:
                continue

            img = Image.open(BytesIO(raw))
            # Resize to max 2048px on the longest side to save tokens
            w, h = img.size
            if w > 2048 or h > 2048:
                scale = 2048 / max(w, h)
                img = img.resize((int(w * scale), int(h * scale)), Image.Resampling.LANCZOS)
            buf = BytesIO()
            img.save(buf, format="JPEG", quality=85)
            b64 = base64.b64encode(buf.getvalue()).decode()
            content.append({
                "type": "image_url",
                "image_url": {"url": f"data:image/jpeg;base64,{b64}"}
            })
            image_count += 1
        except Exception as e:
            logger.warning("Failed to process image for vision agent: %s", e)

    if not image_count and images:
        logger.warning("call_vision_agent: no usable images out of %d provided", len(images))

    try:
        completion = client.chat.completions.create(
            model=actual_model,
            messages=[{"role": "user", "content": content}],
            max_tokens=max_tokens,
            timeout=300,
        )
        return completion.choices[0].message.content or ""
    except Exception as e:
        logger.error("Vision agent call failed: %s", e, exc_info=True)
        return f"// Error: {e} //"


# ── Embeddings (unchanged — Together/OpenAI) ────────────────────────────

def get_embedding(text: str, model_name: str) -> list[float] | None:
    """Generate an embedding via Together.ai or OpenAI."""
    if not text or not text.strip():
        logger.warning("get_embedding called with empty text.")
        return None
    try:
        if "BAAI" in model_name:
            if not TOGETHER_API_KEY:
                logger.error("TOGETHER_API_KEY missing for %s", model_name)
                return None
            headers = {"Authorization": f"Bearer {TOGETHER_API_KEY}"}
            payload = {"model": model_name, "input": text}
            resp = requests.post(
                "https://api.together.xyz/v1/embeddings",
                headers=headers, json=payload, timeout=60,
            )
            resp.raise_for_status()
            return resp.json()["data"][0]["embedding"]

        elif "text-embedding" in model_name:
            if not OPENAI_API_KEY:
                logger.error("OPENAI_API_KEY missing for %s", model_name)
                return None
            headers = {"Authorization": f"Bearer {OPENAI_API_KEY}", "Content-Type": "application/json"}
            payload = {"model": model_name, "input": text}
            resp = requests.post(
                "https://api.openai.com/v1/embeddings",
                headers=headers, json=payload, timeout=60,
            )
            resp.raise_for_status()
            return resp.json()["data"][0]["embedding"]
        else:
            logger.error("Unsupported embedding model: %s", model_name)
            return None
    except Exception as e:
        logger.error("Embedding error for model %s: %s", model_name, e)
        return None


# ── Backward-compatible alias ────────────────────────────────────────────
# Some callers may import call_gemini_vision_agent by the old name
call_gemini_vision_agent = call_vision_agent
