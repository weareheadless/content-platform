# -*- coding: utf-8 -*-
"""
MCP Catalog — text extraction.

Strategy (cheap-first):
  1. PyMuPDF text-layer extraction (free) — most brochures have a text layer.
  2. If extracted text is too sparse (< TEXT_MIN_CHARS), OCR the first
      OCR_MAX_PAGES pages through the configured vision provider (Entrim/Qwen
      by default).

OCR is implemented as a provider-neutral OpenAI-compatible call: render pages
to images with poppler (pdftoppm), send them to the configured vision model,
and parse the markdown output. OpenRouter is used only when explicitly
selected as the MCP vision provider.
"""
import base64
import io
import logging
import json
import os
import re
import subprocess
import tempfile
import time
from pathlib import Path

from . import config

log = logging.getLogger(__name__)

_PROVIDER_COOLDOWN_UNTIL: dict[str, float] = {}

# `chat_completion` returns this as the finish reason when no provider answered.
# Callers must treat it as "unknown", never as "the document has no data":
# recording a provider outage as an empty result is how readable price lists
# became permanent "no price" markers.
PROVIDER_ERROR = "provider_error"


class ProviderUnavailable(RuntimeError):
    """No model answered; the question is still open, not answered with nothing."""


def _has_image(messages: list) -> bool:
    for message in messages or []:
        content = message.get("content") if isinstance(message, dict) else None
        if isinstance(content, list) and any(
                isinstance(part, dict) and part.get("type") == "image_url" for part in content):
            return True
    return False


def _provider_status(exc: Exception) -> int | None:
    """Extract an HTTP status from OpenAI-compatible provider exceptions."""
    for owner in (exc, getattr(exc, "response", None), getattr(exc, "resp", None)):
        if owner is None:
            continue
        for attr in ("status_code", "status"):
            value = getattr(owner, attr, None)
            try:
                if value is not None:
                    return int(value)
            except (TypeError, ValueError):
                pass
    return None


def _provider_key(base_url: str | None) -> str:
    return (base_url or "default").rstrip("/")


def _set_provider_cooldown(base_url: str | None, status: int | None) -> None:
    if status == 402:
        seconds = float(os.getenv("MCP_LLM_PAYMENT_COOLDOWN_SECONDS", "3600"))
    elif status in {401, 403}:
        seconds = float(os.getenv("MCP_LLM_AUTH_COOLDOWN_SECONDS", "300"))
    else:
        return
    _PROVIDER_COOLDOWN_UNTIL[_provider_key(base_url)] = time.monotonic() + seconds


def _provider_on_cooldown(base_url: str | None) -> bool:
    key = _provider_key(base_url)
    until = _PROVIDER_COOLDOWN_UNTIL.get(key, 0.0)
    if until <= time.monotonic():
        _PROVIDER_COOLDOWN_UNTIL.pop(key, None)
        return False
    return True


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


# ── Streaming chat helper ──────────────────────────────────────────────────

def chat_completion(messages: list, model: str, max_tokens: int = 2000,
                    temperature: float = 0.0,
                    response_format: dict | None = None,
                    timeout: int = 180,
                    api_key: str | None = None,
                    base_url: str | None = None,
                    extra_body: dict | None = None,
                    ) -> tuple[str | None, str | None]:
    """Call the provider with STREAMING, returning (content, finish_reason).

    Why streaming: reasoning models (e.g. deepseek-v4-flash) with large token
    budgets can generate for minutes. On a non-streaming call the API gateway
    hits its read timeout and returns 504 to us — even though the provider's
    upstream already completed the request (their logs show 200). With
    stream=True the connection stays active as tokens arrive, so the gateway
    never sees an idle connection and the full response reaches us.

    extra_body: extra provider-specific body params, e.g.
        {"thinking": {"type": "disabled"}} to turn off chain-of-thought on
        reasoning models (huge speed + token saving).

    Returns (None, PROVIDER_ERROR) when no provider answered. An image call whose
    provider is unavailable is retried over the host chain (`llm_chain`:
    commandcode, openrouter, opencode on DeepSeek 4.1, which reads images).
    Entrim ran out of credits on 2026-12-03 and every image-only price list read
    after that was recorded as "no price".
    """
    content, finish = _chat_completion_once(
        messages, model, max_tokens, temperature, response_format, timeout,
        api_key, base_url, extra_body)
    if finish != PROVIDER_ERROR or not _has_image(messages):
        return content, finish
    from . import llm_chain

    payload: dict = {"max_tokens": max_tokens, "temperature": temperature}
    if response_format:
        payload["response_format"] = response_format
    try:
        response, provider = llm_chain.chat(messages=messages, payload=payload,
                                            timeout=float(timeout))
    except llm_chain.LLMUnavailable as exc:
        log.warning("vision fallback over the host chain failed: %s", exc)
        return None, PROVIDER_ERROR
    choice = (response.get("choices") or [{}])[0] or {}
    message = choice.get("message") or {}
    # CommandCode can return the answer in `reasoning_content` with empty content.
    # Only a JSON object found there counts; the reasoning prose itself is not an
    # answer and would read as malformed JSON.
    text = message.get("content") or ""
    if not text.strip():
        reasoning = message.get("reasoning_content") or ""
        start, end = reasoning.rfind("{"), reasoning.rfind("}")
        candidate = reasoning[reasoning.find("{"):end + 1] if start != -1 and end > start else ""
        try:
            json.loads(candidate)
            text = candidate
        except ValueError:
            text = ""
    log.info("vision answered by %s/%s after %s was unavailable",
             provider.name, provider.model, _provider_key(base_url))
    return text, choice.get("finish_reason")


def _chat_completion_once(messages, model, max_tokens, temperature, response_format,
                          timeout, api_key, base_url, extra_body):
    from openai import OpenAI

    if not api_key:
        log.warning("No API key — skipping chat completion")
        return None, PROVIDER_ERROR

    if _provider_on_cooldown(base_url):
        log.debug("chat completion skipped while provider cooldown is active: %s",
                  _provider_key(base_url))
        return None, PROVIDER_ERROR

    client = OpenAI(api_key=api_key, base_url=base_url)
    try:
        resp = client.chat.completions.create(
            model=model,
            messages=messages,
            max_tokens=max_tokens,
            temperature=temperature,
            response_format=response_format,
            stream=True,
            timeout=timeout,
            extra_body=extra_body or {},
        )
        parts: list[str] = []
        finish = None
        for chunk in resp:
            choices = getattr(chunk, "choices", None)
            if not choices:
                continue
            delta = choices[0].delta
            if delta and getattr(delta, "content", None):
                parts.append(delta.content)
            if choices[0].finish_reason:
                finish = choices[0].finish_reason
        return "".join(parts), finish
    except Exception as e:
        status = _provider_status(e)
        _set_provider_cooldown(base_url, status)
        if status == 402:
            log.error("chat completion disabled for this provider after HTTP 402 "
                      "until credits are restored")
        log.warning(f"chat completion failed: {e}")
        return None, PROVIDER_ERROR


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
    with open(image_path, "rb") as f:
        b64 = base64.b64encode(f.read()).decode()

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
                {"type": "image_url", "image_url": {"url": f"data:image/jpeg;base64,{b64}"}},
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

            with open(images[0], "rb") as f:
                b64 = base64.b64encode(f.read()).decode()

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
                            {"type": "image_url", "image_url": {"url": f"data:image/jpeg;base64,{b64}"}},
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

def extract_text(pdf_path: Path, doc_type: str | None = None) -> tuple[str, str | None]:
    """Extract text from a PDF. Returns (text, engine_used).

    engine_used is None when no extraction happened (e.g. not a PDF).

    For price_list documents, fitz text is discarded in favour of OCR because
    price lists are table-heavy (columns on separate lines after fitz
    extraction). The vision model preserves the table structure as markdown
    tables, which the price/sqm pipeline can then parse deterministically.
    """
    if pdf_path.suffix.lower() != ".pdf":
        return "", None

    # 1. Free text layer (skipped for price lists — table column information
    #    is lost in fitz extraction; OCR preserves it).
    text = ""
    if doc_type != "price_list":
        text = extract_text_fitz(pdf_path)
        if len(text.strip()) >= config.TEXT_MIN_CHARS:
            return text, "fitz"

    # 2. OCR fallback (always used for price_list PDFs).
    if config.OCR_ENGINE == "zerox":
        ocr_text = extract_text_zerox(pdf_path, doc_type=doc_type)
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
