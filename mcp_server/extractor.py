# -*- coding: utf-8 -*-
"""
MCP Catalog — text extraction.

Strategy (cheap-first):
  1. PyMuPDF text-layer extraction (free) — most brochures have a text layer.
  2. If extracted text is too sparse (< TEXT_MIN_CHARS), OCR the first
     OCR_MAX_PAGES pages via Zerox (OpenRouter vision model, qwen by default).

Zerox is implemented as a direct OpenRouter call (no extra SDK): render pages
to images with poppler (pdftoppm), send them to the vision model, and parse
the markdown output. This keeps the whole system on the existing OpenRouter
key — no new vendor.
"""
import base64
import io
import logging
import re
import subprocess
import tempfile
from pathlib import Path

from . import config

log = logging.getLogger(__name__)


# ── PyMuPDF text layer ─────────────────────────────────────────────────────

def extract_text_fitz(pdf_path: Path, max_pages: int | None = None) -> str:
    """Extract text from a PDF's text layer with PyMuPDF. Returns '' if none."""
    import fitz  # PyMuPDF

    max_pages = max_pages or config.TEXT_MAX_PAGES
    chunks: list[str] = []
    try:
        doc = fitz.open(str(pdf_path))
        for i, page in enumerate(doc):
            if i >= max_pages:
                break
            chunks.append(page.get_text("text"))
        doc.close()
    except Exception as e:
        log.warning(f"fitz extraction failed for {pdf_path.name}: {e}")
    return "\n".join(chunks)


# ── Zerox OCR (OpenRouter vision model) ────────────────────────────────────

def _render_pages_to_images(pdf_path: Path, max_pages: int, out_dir: Path) -> list[Path]:
    """Render PDF pages to JPEGs with poppler (pdftoppm)."""
    out_dir.mkdir(parents=True, exist_ok=True)
    prefix = out_dir / "page"
    cmd = [
        "pdftoppm", "-jpeg", "-r", str(config.OCR_DPI),
        "-f", "1", "-l", str(max_pages),
        str(pdf_path), str(prefix),
    ]
    try:
        subprocess.run(cmd, check=True, capture_output=True, timeout=300)
    except Exception as e:
        log.warning(f"pdftoppm failed for {pdf_path.name}: {e}")
        return []
    return sorted(out_dir.glob("page-*.jpg"))


def _zerox_ocr_page(image_path: Path, page_num: int, total: int) -> str:
    """OCR a single page image via the OpenRouter vision model."""
    from openai import OpenAI

    client = OpenAI(
        api_key=config.OPENROUTER_API_KEY,
        base_url="https://openrouter.ai/api/v1",
    )
    with open(image_path, "rb") as f:
        b64 = base64.b64encode(f.read()).decode()

    prompt = (
        "You are an OCR engine for real-estate documents. Transcribe ALL text "
        "from this page (English or Spanish) into clean markdown.\n\n"
        "CRITICAL RULES:\n"
        "1. If the page contains a TABLE or GRID (price list, availability "
        "table, spec sheet), transcribe it as a markdown table preserving "
        "columns and rows EXACTLY. Include ALL cells — prices, unit codes, "
        "statuses, areas. Do not drop columns.\n"
        "2. If the page is a FLOOR PLAN / MAP with unit labels scattered "
        "across a drawing, output a markdown table of the form "
        "`| Unit | Status |` pairing each unit label with its status. "
        "Use the legend and the spatial position of labels to pair them.\n"
        "3. Preserve numbers, prices, and currency symbols exactly.\n"
        "4. Output ONLY the transcription, no commentary.\n\n"
        f"Page {page_num}/{total}."
    )
    try:
        resp = client.chat.completions.create(
            model=config.OCR_VISION_MODEL,
            messages=[{
                "role": "user",
                "content": [
                    {"type": "text", "text": prompt},
                    {"type": "image_url", "image_url": {"url": f"data:image/jpeg;base64,{b64}"}},
                ],
            }],
            max_tokens=2048,
            temperature=0.0,
            timeout=180,
        )
        return resp.choices[0].message.content or ""
    except Exception as e:
        log.warning(f"Zerox OCR failed on page {page_num}: {e}")
        return ""


def extract_text_zerox(pdf_path: Path, max_pages: int | None = None) -> str:
    """OCR a PDF via Zerox-style OpenRouter vision calls."""
    max_pages = max_pages or config.OCR_MAX_PAGES
    with tempfile.TemporaryDirectory(prefix="mcp_ocr_") as tmp:
        images = _render_pages_to_images(pdf_path, max_pages, Path(tmp))
        if not images:
            return ""
        parts = []
        for i, img in enumerate(images, start=1):
            parts.append(_zerox_ocr_page(img, i, len(images)))
        return "\n\n".join(parts)


# ── Orchestration ──────────────────────────────────────────────────────────

def extract_text(pdf_path: Path) -> tuple[str, str | None]:
    """Extract text from a PDF. Returns (text, engine_used).

    engine_used is None when no extraction happened (e.g. not a PDF).
    """
    if pdf_path.suffix.lower() != ".pdf":
        return "", None

    # 1. Free text layer.
    text = extract_text_fitz(pdf_path)
    if len(text.strip()) >= config.TEXT_MIN_CHARS:
        return text, "fitz"

    # 2. OCR fallback.
    if config.OCR_ENGINE == "zerox":
        log.info(f"Text layer sparse ({len(text.strip())} chars) — OCR via Zerox: {pdf_path.name}")
        ocr_text = extract_text_zerox(pdf_path)
        if len(ocr_text.strip()) >= config.TEXT_MIN_CHARS:
            return ocr_text, "zerox"
        # Merge whatever we got.
        combined = (text + "\n" + ocr_text).strip()
        return combined, "zerox" if combined else None

    return text, "fitz" if text.strip() else None


def save_text(text: str, text_path: Path) -> None:
    text_path.parent.mkdir(parents=True, exist_ok=True)
    text_path.write_text(text, encoding="utf-8")


def clean_text(text: str, max_chars: int = 20000) -> str:
    """Trim + collapse whitespace for LLM consumption."""
    text = re.sub(r"[ \t]+", " ", text)
    text = re.sub(r"\n{3,}", "\n\n", text)
    return text[:max_chars]