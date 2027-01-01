# -*- coding: utf-8 -*-
"""
MCP Catalog — text extraction.

Strategy (cheap-first):
  1. Layout-preserved text-layer extraction (free) for every PDF, price lists
     included: `pdftotext -layout`, falling back to PyMuPDF `sort=True`.
  2. Only if that layer is too sparse (< TEXT_MIN_CHARS), OCR the first
      OCR_MAX_PAGES pages through the configured vision provider.

OCR is implemented as a provider-neutral OpenAI-compatible call: render pages
to images with poppler (pdftoppm), send them to the configured vision model,
and parse the markdown output. Every model call goes through the host
`llm_chain`.
"""
import io
import logging
import json
import os
import re
import shutil
import subprocess
import tempfile
import time
from pathlib import Path

from . import config, image_data_url

log = logging.getLogger(__name__)

# `chat_completion` returns this as the finish reason when no provider answered.
# Callers must treat it as "unknown", never as "the document has no data":
# recording a provider outage as an empty result is how readable price lists
# became permanent "no price" markers.
PROVIDER_ERROR = "provider_error"


class ProviderUnavailable(RuntimeError):
    """No model answered; the question is still open, not answered with nothing."""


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
    return "\f".join(chunks)


def extract_text_layout(pdf_path: Path, max_pages: int | None = None) -> str:
    """Extract a PDF's text layer with its table layout preserved.

    Uses ``pdftotext -layout`` when the binary is available (keeps columns and
    rows on their lines, which is what price-list tables need) and PyMuPDF
    with ``sort=True`` otherwise. Returns '' when no text layer can be read.
    """
    max_pages = max_pages or config.TEXT_MAX_PAGES
    pdftotext = shutil.which("pdftotext")
    if pdftotext:
        cmd = [pdftotext, "-layout", "-f", "1", "-l", str(max_pages),
               str(pdf_path), "-"]
        try:
            completed = subprocess.run(
                cmd, check=True, capture_output=True, timeout=120,
            )
            return completed.stdout.decode("utf-8", errors="ignore")
        except Exception as e:
            log.warning(f"pdftotext extraction failed for {pdf_path.name}: {e}")
            return ""
    try:
        import fitz  # PyMuPDF
        doc = fitz.open(str(pdf_path))
        chunks: list[str] = []
        for i, page in enumerate(doc):
            if i >= max_pages:
                break
            chunks.append(page.get_text(sort=True))
        doc.close()
        return "\f".join(chunks)
    except Exception as e:
        log.warning(f"fitz layout extraction failed for {pdf_path.name}: {e}")
    return ""


# ── Streaming chat helper ──────────────────────────────────────────────────

def _has_image_part(messages: list) -> bool:
    for message in messages or []:
        content = message.get("content") if isinstance(message, dict) else None
        if isinstance(content, list) and any(
                isinstance(part, dict) and part.get("type") == "image_url"
                for part in content):
            return True
    return False


def _vision_providers(messages: list):
    """Providers for a call carrying images when MCP_VISION_MODEL is set.

    A gateway route id (``custom-opencode-go/...``) is valid only on the
    OpenCode provider; other providers would reject it and stop the chain.
    Returns None to use the normal chain.
    """
    model = config.VISION_CHAIN_MODEL
    if not model or not _has_image_part(messages):
        return None
    import dataclasses
    from . import llm_chain
    providers = llm_chain.chain()
    if model.startswith("custom-opencode-go/"):
        providers = [p for p in providers if p.name == "opencode"] or providers
    return [dataclasses.replace(p, model=model) for p in providers]


def chat_completion(messages: list, model: str | None = None, max_tokens: int | None = None,
                    temperature: float = 0.0,
                    response_format: dict | None = None,
                    timeout: int = 180,
                    api_key: str | None = None,
                    base_url: str | None = None,
                    extra_body: dict | None = None,
                    purpose: str | None = None,
                    dev_slug: str | None = None,
                    ref: str | None = None,
                    ) -> tuple[str | None, str | None]:
    """Every model call in the catalogue, text and image: (content, finish_reason).

    One path: the host chain in `/SOCIAL/configs/llm.env` (`llm_chain`:
    commandcode, then openrouter, then opencode, each on DeepSeek V4.1 Flash,
    which also reads images). The first provider with a key and credit answers.

    `model`, `api_key`, `base_url` and `extra_body` are accepted so existing
    callers need no change, and are ignored: a per-call vendor is how Entrim
    (dead since 2026-12-03, HTTP 402) silently stopped every text and image read
    while other keys had credit. Provider-specific body flags are dropped for the
    same reason — a flag one gateway accepts, another rejects.

    Returns (None, PROVIDER_ERROR) when no provider answered, which callers must
    treat as "not read", never as "nothing there".
    """
    from . import llm_chain

    payload: dict = {"temperature": temperature}
    if response_format:
        payload["response_format"] = response_format
    metadata: dict = {}
    if purpose is not None:
        metadata["purpose"] = purpose
    if dev_slug is not None:
        metadata["dev_slug"] = dev_slug
    if ref is not None:
        metadata["ref"] = ref
    providers = _vision_providers(messages)
    if providers is not None:
        metadata["providers"] = providers
    try:
        response, provider = llm_chain.chat(messages=messages, payload=payload,
                                            timeout=float(timeout), **metadata)
    except llm_chain.LLMUnavailable as exc:
        log.warning("no provider in llm.env answered: %s", str(exc)[:300])
        return None, PROVIDER_ERROR
    choice = (response.get("choices") or [{}])[0] or {}
    message = choice.get("message") or {}
    # CommandCode can return the answer in `reasoning_content` with empty content.
    # Only a JSON object found there counts; the reasoning prose itself is not an
    # answer and would read as malformed JSON.
    text = message.get("content") or ""
    if not text.strip():
        reasoning = message.get("reasoning_content") or ""
        start, end = reasoning.find("{"), reasoning.rfind("}")
        candidate = reasoning[start:end + 1] if start != -1 and end > start else ""
        try:
            json.loads(candidate)
            text = candidate
        except ValueError:
            text = ""
    log.debug("answered by %s/%s", provider.name, provider.model)
    return text, choice.get("finish_reason")


# ── OCR (configured Qwen vision model) ─────────────────────────────────────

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


def render_pdf_pages(pdf_path: Path, max_pages: int, dpi: int = 150) -> list[Path]:
    """Render PDF pages to JPEGs for direct vision queries.

    Used by the "OCR not possible → LLM reads the PDF directly" fallbacks
    (extract_info full-doc vision, price_sqm vision). A lower DPI than OCR
    keeps the multi-page input cheap while staying readable to the model.

    Returns a temp dir + sorted page images. Caller must keep the dir alive
    for the duration of the vision call (it is deleted on GC).
    """
    import tempfile as _tempfile

    out_dir = Path(_tempfile.mkdtemp(prefix="mcp_vision_"))
    prefix = out_dir / "page"
    cmd = [
        "pdftoppm", "-jpeg", "-r", str(dpi),
        "-f", "1", "-l", str(max_pages),
        str(pdf_path), str(prefix),
    ]
    try:
        subprocess.run(cmd, check=True, capture_output=True, timeout=300)
    except Exception as e:
        log.warning(f"pdftoppm failed for {pdf_path.name}: {e}")
        return []
    return sorted(out_dir.glob("page-*.jpg"))


def render_pdf_contact_sheets(pdf_path: Path, max_pages: int, dpi: int = 110,
                              pages_per_sheet: int = 4) -> list[Path]:
    """Render many PDF pages into a few contact-sheet (grid) images.

    Sending 20-40 individual full-page images to the vision model is expensive
    and can exceed its image-input limit. Instead we tile the pages onto a
    small number of grid images (e.g. 4 pages per sheet), so the whole
    brochure fits in a handful of inputs while every page is still readable for
    content (discovery of features/amenities/design).

    Used for the full-document vision extractor, where the goal is to scan the
    ENTIRE deck (not just the first 3 pages) to catch details like reception,
    landscaping, and construction/design specifics that appear on later pages.

    Returns a temp dir + sorted contact-sheet JPEGs.
    """
    import tempfile as _tempfile
    from PIL import Image as _PILImage

    sheets_dir = Path(_tempfile.mkdtemp(prefix="mcp_vision_sheets_"))
    page_dir = Path(_tempfile.mkdtemp(prefix="mcp_vision_pages_"))
    cmd = [
        "pdftoppm", "-jpeg", "-r", str(dpi),
        "-f", "1", "-l", str(max_pages),
        str(pdf_path), str(page_dir / "page"),
    ]
    try:
        subprocess.run(cmd, check=True, capture_output=True, timeout=300)
    except Exception as e:
        log.warning(f"pdftoppm failed (contact sheet) for {pdf_path.name}: {e}")
        return []
    pages = sorted(page_dir.glob("page-*.jpg"))
    if not pages:
        return []

    # Tile pages onto grids. `pages_per_sheet` trades legibility vs. input
    # count (default 2x2 = 4 pages/sheet). Pick a near-square grid: 2 -> 2x1,
    # 4 -> 2x2, 6 -> 3x2, 9 -> 3x3.
    import math as _math
    cols = max(1, int(_math.ceil(_math.sqrt(pages_per_sheet))))
    rows = max(1, int(_math.ceil(pages_per_sheet / cols)))
    per_sheet = cols * rows
    # Need stable cell size: use the first page's aspect ratio so every sheet
    # has uniform cells. Reserve a small gutter for visual separation.
    first = _PILImage.open(pages[0])
    cell_w, cell_h = first.size
    first.close()
    gutter = max(2, cell_w // 40)
    sheet_w = cell_w * cols + gutter * (cols + 1)
    sheet_h = cell_h * rows + gutter * (rows + 1)

    sheet_paths: list[Path] = []
    for start in range(0, len(pages), per_sheet):
        batch = pages[start:start + per_sheet]
        sheet = _PILImage.new("RGB", (sheet_w, sheet_h), (255, 255, 255))
        for idx, pg in enumerate(batch):
            im = _PILImage.open(pg)
            im.thumbnail((cell_w, cell_h))  # maintain aspect, never upscale
            c = idx % cols
            r = idx // cols
            x = gutter + c * (cell_w + gutter)
            y = gutter + r * (cell_h + gutter)
            sheet.paste(im, (int(x), int(y)))
            im.close()
        out = sheets_dir / f"sheet-{start // per_sheet + 1:02d}.jpg"
        sheet.save(out, "JPEG", quality=85)
        sheet.close()
        sheet_paths.append(out)

    return sheet_paths


# ── OCR prompt variants ──────────────────────────────────────────────────

_OCR_PROMPT_GENERIC = (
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
    "4. Output ONLY the transcription, no commentary."
)

_OCR_PROMPT_PRICELIST = (
    "You are an OCR engine for real-estate PRICE LIST pages. This page "
    "contains unit prices, sizes (m²), and availability.\n\n"
    "CRITICAL RULES:\n"
    "1. Transcribe EVERYTHING as one or more markdown tables that preserve "
    "columns EXACTLY. This is a PRICE LIST — prices, sizes (m²), unit "
    "codes, and statuses must all appear in their correct columns.\n"
    "2. If a column header is missing or combined (e.g. 'Construcción m2' "
    "in one cell), keep the header label in the markdown header row.\n"
    "3. Preserve numbers, prices, and currency symbols exactly as shown.\n"
    "4. If there is a legend, notes, or footnotes below the table, include "
    "them after the table as plain text.\n"
    "5. Output ONLY the transcription, no commentary."
)


def _zerox_ocr_page(image_path: Path, page_num: int, total: int,
                    max_tokens: int = 0, is_price_list: bool = False) -> str:
    """OCR a single page image via the vision model."""
    url = image_data_url.data_url_for_path(image_path)

    prompt = (
        (_OCR_PROMPT_PRICELIST if is_price_list else _OCR_PROMPT_GENERIC)
        + f"\n\nPage {page_num}/{total}."
    )
    budget = max_tokens or config.OCR_MAX_TOKENS
    content, _ = chat_completion(
        messages=[{
            "role": "user",
            "content": [
                {"type": "text", "text": prompt},
                {"type": "image_url", "image_url": {"url": url}},
            ],
        }],
        model=config.OCR_VISION_MODEL,
        max_tokens=budget,
        timeout=180,
        api_key=config.VISION_API_KEY,
        base_url=config.VISION_BASE_URL,
    )
    if content is None:
        log.warning(f"Zerox OCR failed on page {page_num}")
        return ""
    return content


def extract_text_zerox(pdf_path: Path, max_pages: int | None = None,
                       doc_type: str | None = None) -> str:
    """OCR a PDF via Zerox-style OpenRouter vision calls.

    Args:
        pdf_path: Path to the PDF.
        max_pages: Max pages to OCR (default: config.OCR_MAX_PAGES).
        doc_type: Document type. "price_list" docs get a higher token budget
            and a table-focused prompt.
    """
    max_pages = max_pages or config.OCR_MAX_PAGES
    is_price_list = doc_type == "price_list"
    max_tokens = config.OCR_PRICELIST_MAX_TOKENS if is_price_list else 0
    with tempfile.TemporaryDirectory(prefix="mcp_ocr_") as tmp:
        images = _render_pages_to_images(pdf_path, max_pages, Path(tmp))
        if not images:
            return ""
        parts = []
        for i, img in enumerate(images, start=1):
            parts.append(_zerox_ocr_page(img, i, len(images),
                                         max_tokens=max_tokens,
                                         is_price_list=is_price_list))
        return "\n\n".join(parts)


# ── Direct vision query (no OCR) ──────────────────────────────────────────
#
# For price lists, instead of OCR → text → LLM (which fails on tables), we
# send the rendered PDF page directly to the vision model with a precise
# question. This is used by extract_info (price_range) and price_sqm.

_VISION_QUESTION_PROMPT = """You are a real-estate data analyst. This is a photo of a PRICE LIST / AVAILABILITY page for a real estate development.

Look at the table and answer the question below. Be precise — read the actual numbers from the image.

Question: {question}

Keep your answer short and direct — just the facts, no commentary."""


def ask_vision(pdf_path: Path, question: str, max_tokens: int = 2000,
               max_pages: int = 3, retries: int = 1,
               start_page: int = 1, time_budget: float | None = None) -> str | None:
    """Render PDF pages and ask the vision model a question directly.

    Tries pages from `start_page` to `start_page + max_pages - 1` and
    returns the first non-trivial answer.

    A hard wall-clock time budget bounds the whole crawl so a slow provider
    (or a multi-page price list) can never turn a simple "what's the price?"
    question into a 30-minute run. Defaults are 3 pages, 1 retry, and a 300s
    (5 min) budget — wide enough to get a real answer, bounded enough to
    avoid the old 60-minute worst case.

    Args:
        pdf_path: Path to the PDF.
        question: The question to ask.
        max_tokens: Max tokens for the response.
        max_pages: Max pages to try.
        retries: Number of retries on empty/truncated response.
        start_page: First page to try (1-indexed).
        time_budget: Max wall-clock seconds for the whole call. Defaults to
            config.VISION_TIME_BUDGET_SECONDS.

    Returns:
        The model's response text, or None on failure.
    """
    if not config.VISION_API_KEY:
        log.warning("VISION_API_KEY not set — skipping vision query")
        return None

    import time as _time
    budget = time_budget if time_budget is not None else config.VISION_TIME_BUDGET_SECONDS
    deadline = _time.monotonic() + budget

    prompt = _VISION_QUESTION_PROMPT.format(question=question)

    for page in range(start_page, start_page + max_pages):
        if _time.monotonic() > deadline:
            log.warning(f"ask_vision time budget ({budget}s) exceeded — stopping")
            break
        # Render page.
        with tempfile.TemporaryDirectory(prefix="mcp_vision_") as tmp:
            out_dir = Path(tmp)
            prefix = out_dir / "page"
            cmd = [
                "pdftoppm", "-jpeg", "-r", str(config.OCR_DPI),
                "-f", str(page), "-l", str(page),
                str(pdf_path), str(prefix),
            ]
            try:
                subprocess.run(cmd, check=True, capture_output=True, timeout=120)
            except Exception:
                continue

            images = sorted(out_dir.glob("page-*.jpg"))
            if not images:
                continue

            url = image_data_url.data_url_for_path(images[0])

        # Try with increasing token budgets.
        budget = max_tokens
        for attempt in range(retries + 1):
            remaining = deadline - _time.monotonic()
            if remaining <= 0:
                log.warning(f"ask_vision time budget ({budget}s) exceeded — stopping")
                break
            try:
                content, finish = chat_completion(
                    messages=[{
                        "role": "user",
                        "content": [
                            {"type": "text", "text": prompt},
                            {"type": "image_url", "image_url": {"url": url}},
                        ],
                    }],
                    model=config.OCR_VISION_MODEL,
                    max_tokens=budget,
                    # Bound this single call to the remaining budget so the
                    # whole crawl can't overshoot the wall-clock limit.
                    timeout=min(240, max(1, remaining)),
                    api_key=config.VISION_API_KEY,
                    base_url=config.VISION_BASE_URL,
                )

                if content and len(content) > 10:
                    # Skip responses that say "no prices" or "cannot determine"
                    low = content.lower()
                    if any(phrase in low for phrase in
                           ["no prices", "cannot determine", "not listed",
                            "no unit prices", "no price list", "cover page",
                            "title page", "does not contain"]):
                        log.info(f"Vision query page {page}: cover page (no prices), trying next page")
                        break
                    return content

                if finish == "length" or not content:
                    budget = budget * 2
                    log.warning(f"Vision query page {page} returned finish={finish}, "
                                f"retrying with budget {budget}")
                    continue
            except Exception as e:
                log.warning(f"Vision query failed on page {page} (attempt {attempt}): {e}")
                continue

    return None


# ── Orchestration ──────────────────────────────────────────────────────────

def extract_text(pdf_path: Path, doc_type: str | None = None, *,
                 local_only: bool = False) -> tuple[str, str | None]:
    """Extract text from a PDF. Returns (text, engine_used).

    engine_used is None when no extraction happened (e.g. not a PDF).

    Every PDF — price lists included — first takes its text layer with the
    layout preserved (``pdftotext -layout``, else PyMuPDF sorted). A layer of
    at least ``config.TEXT_MIN_CHARS`` characters is returned with engine
    ``"layout"``. Only when there is no usable layer does OCR run through the
    configured OCR engine.
    """
    if pdf_path.suffix.lower() != ".pdf":
        return "", None

    # 1. Free text layer with layout preserved (price lists included — tables
    #    keep their columns and rows).
    text = extract_text_layout(pdf_path)
    if len(text.strip()) >= config.TEXT_MIN_CHARS:
        return text, "layout"

    # Ingest and text maintenance never buy an OCR pass. The reserved reader
    # can use the PDF itself when neither local text source is usable.
    if local_only:
        if shutil.which("tesseract"):
            with tempfile.TemporaryDirectory() as tmp:
                parts = []
                for page in _render_pages_to_images(pdf_path, config.OCR_MAX_PAGES, Path(tmp)):
                    try:
                        result = subprocess.run(
                            ["tesseract", str(page), "stdout", "-l", "spa+eng"],
                            capture_output=True, check=True, timeout=90, text=True)
                        parts.append(result.stdout.strip())
                    except (OSError, subprocess.SubprocessError) as exc:
                        parts.append("")
                        log.warning("Local OCR failed for %s: %s", pdf_path.name, exc)
                ocr = "\f".join(parts)
                if len(ocr.strip()) > len(text.strip()):
                    return ocr, "tesseract"
        return text, "layout" if text.strip() else None

    # 2. OCR fallback only when the layer is absent/too sparse.
    if config.OCR_ENGINE == "zerox":
        ocr_text = extract_text_zerox(pdf_path, doc_type=doc_type)
        if len(ocr_text.strip()) >= config.TEXT_MIN_CHARS:
            return ocr_text, "zerox"
        # Merge whatever we got.
        combined = (text + "\n" + ocr_text).strip()
        return combined, "zerox" if combined else None

    return text, "layout" if text.strip() else None


def save_text(text: str, text_path: Path) -> None:
    text_path.parent.mkdir(parents=True, exist_ok=True)
    text_path.write_text(text, encoding="utf-8")


def clean_text(text: str, max_chars: int = 20000) -> str:
    """Trim + collapse whitespace for LLM consumption."""
    text = re.sub(r"[ \t]+", " ", text)
    text = re.sub(r"\n{3,}", "\n\n", text)
    return text[:max_chars]
