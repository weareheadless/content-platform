# -*- coding: utf-8 -*-
"""Position-preserving blocks from one extracted document's text.

The reviewer used to get `text[:4000] + " [...] " + text[-1500:]` after every
whitespace run had been collapsed, so page breaks, headings, table headers and
the row a number belongs to were gone before the model read them; a terrace area
could then read as a built area and a caption as a description.

Here a document keeps its layout: ordered blocks — heading, paragraph, table
(header row attached to its rows), page marker, footnote — selected whole under a
character budget, preferring blocks that plausibly carry property facts and
reporting exactly what was not shown. Rendering changes only whitespace and line
separation plus labels on their own line (`[page 3]`, `[table]`, `[note]`,
`[...]`), never a character inside a content line, so a quote copied from the
excerpt is still a contiguous passage of the document's full text once
`listing_review._normalize_quote` collapses whitespace.
"""
from __future__ import annotations

import re
import textwrap

# Bumped whenever block detection or rendering changes: a decision made from a
# different rendering must not be reused as if it saw the same evidence.
RENDER_VERSION = "source-context-1"
# A longer block is cut at line boundaries (never inside a line) so an over-budget
# document can keep part of a long table. Every dropped block is named in
# `omitted_sections` up to MAX_OMITTED_ENTRIES; beyond that one summary entry
# accounts for the rest, so the packet stays bounded and still adds up.
MAX_BLOCK_CHARS, MAX_OMITTED_ENTRIES, _BLOCK_OVERHEAD = 1200, 80, 12
PAGE_LABEL, TABLE_LABEL, NOTE_LABEL, OMITTED_LABEL = (
    "[page {page}]", "[table]", "[note]", "[...]")

_PAGE_WORD = re.compile(
    r"^[\s\-–—|]*(?:PAGE|P[ÁA]G(?:INA)?|PAG(?:INA)?|PG)\.?\s*[:.\-]?\s*(\d{1,3})"
    r"(?:\s*(?:OF|DE|/)\s*(\d{1,3}))?[\s\-–—|]*$", re.IGNORECASE)
_PAGE_RATIO = re.compile(r"^[\s\-–—]*(\d{1,3})\s*(?:OF|/)\s*(\d{1,3})[\s\-–—]*$",
                         re.IGNORECASE)
_FOOTNOTE = re.compile(
    r"^(?:[*†‡§¶]|\[\d{1,2}\]|\(\d{1,2}\)|[\u00b9\u00b2\u00b3\u2070-\u2079])")
_CURRENCY = re.compile(r"[$€£]|\b(?:MXN|USD|EUR|CAD|COP|ARS)\b", re.IGNORECASE)
_MEASURE = re.compile(
    r"\b\d+(?:[.,]\d+)?\s*(?:m2|m²|mts?\.?2?|sq\.?\s?m\.?|sqm|m\b|km2?|ha\b|hect)",
    re.IGNORECASE)
_YEAR, _DIGITS = re.compile(r"\b(?:19|20)\d{2}\b"), re.compile(r"\d")
# The property facts the task names (price, area, bedrooms, bathrooms, delivery,
# amenities, location, unit types), in the two languages the documents and the
# site are written in. Layout detection uses only the text's shape; a cue only
# ranks a block that is already a block.
_FACT_CUE = re.compile(
    r"\b(?:precio|price|rec[áa]mara|recamara|dormitorio|bedroom|ba[ñn]o|"
    r"bathroom|terraza|terrace|balc[óo]n|balcony|lote|lot|estacionamiento|"
    r"parking|entrega|delivery|amenidad|amenit|ubicaci[óo]n|location|tipolog|"
    r"unit\s+type|modelo|medidas|dimension|superficie|built|interior|nivel|"
    r"floor|alberca|pool|gimnasio|gym|dep[óo]sito|deposit|enganche|"
    r"down\s+payment|mensualidad|monthly|renta|mantenimiento|maintenance)\b",
    re.IGNORECASE)


# ── layout detection: from the text's own shape, never from its content ─────

def _fields(line: str):
    """The column cells of `line`, or `None` when it is not a table row."""
    stripped = line.strip()
    if not stripped:
        return None
    if "|" in stripped:  # empty cells are columns, so they are kept
        cells = [cell.strip() for cell in stripped.strip("|").split("|")]
    elif "\t" in stripped:
        cells = [cell.strip() for cell in stripped.split("\t")]
    else:
        cells = [cell for cell in re.split(r"\s{2,}", stripped) if cell.strip()]
    return cells if len(cells) >= 2 else None


def _table_run(lines: list[str], start: int):
    """The consecutive lines from `start` that form one table, or `None`."""
    first = _fields(lines[start])
    run = [lines[start]] if first else []
    for line in lines[start + 1:] if first else []:
        cells = _fields(line)
        if cells is None or len(cells) != len(first):
            break
        run.append(line)
    if len(run) < 2:  # one row is not a table
        return None
    if not any("|" in line or "\t" in line for line in run):
        # Two-space columns are only a table when they carry numbers and are not
        # wrapped prose that happens to line up once.
        if sum(1 for line in run if _DIGITS.search(line)) < 2:
            return None
        if max(len(line) for line in run) > 240:
            return None
    return run


def _is_heading(line: str) -> bool:
    """A short, title-like line that labels the text around it."""
    text = line.strip()
    if not (2 <= len(text) <= 90) or text[-1] in ".,;" or len(text.split()) > 10:
        return False
    letters = [character for character in text if character.isalpha()]
    if len(letters) < 2:
        return False
    upper = sum(1 for character in letters if character.isupper()) / len(letters)
    return upper >= 0.7 or text.endswith(":") or all(
        word[0].isupper() for word in text.split() if word[0].isalpha())


def _page_numbers(lines: list[str]) -> list[int | None]:
    """The page each line announces, or `None` for an ordinary line.

    A bare number is never a page marker: a price list is full of them. An
    explicit `page N` / `PÁGINA N` line counts. A bare `N of M` / `N/M` counts
    only when the document uses that shape at least twice, which is what makes it
    page numbering rather than a stray fraction.
    """
    short = [line.strip() if len(line.strip()) <= 40 else "" for line in lines]
    repeated = sum(1 for text in short if text and _PAGE_RATIO.match(text)) >= 2
    numbers: list[int | None] = []
    for text in short:
        match = _PAGE_WORD.match(text) if text else None
        if match:
            numbers.append(int(match.group(1)) or None)
        elif repeated and text and _PAGE_RATIO.match(text):
            numbers.append(int(_PAGE_RATIO.match(text).group(1)) or None)
        else:
            numbers.append(None)
    return numbers


def _chunks(lines: list[str], limit: int = MAX_BLOCK_CHARS) -> list[list[str]]:
    """Consecutive line groups that each fit `limit`.

    An over-long line is wrapped at whitespace (an unbroken token at the limit),
    so a PDF that extracts as one long line can still be shown. Wrapping only
    changes whitespace, which quote normalization already collapses.
    """
    chunks, current, size = [], [], 0
    for line in lines:
        for piece in (textwrap.wrap(line, limit) if len(line) > limit else [line]):
            if current and size + len(piece) + 1 > limit:
                chunks.append(current)
                current, size = [], 0
            current.append(piece)
            size += len(piece) + 1
    return chunks + [current] if current else chunks


def _blocks(lines: list[str], page: int, kind: str = "paragraph") -> list[dict]:
    return [{"kind": kind, "page": page, "text": "\n".join(chunk)}
            for chunk in _chunks([line.strip() for line in lines])]


def _table_blocks(lines: list[str], page: int) -> list[dict]:
    """One table as header-attached blocks, header repeated when it is cut."""
    header, current, blocks = lines[0].strip(), [], []
    for row in (line.strip() for line in lines[1:]):
        size = len(header) + sum(len(item) + 1 for item in current) + len(row)
        if current and size + 2 > MAX_BLOCK_CHARS:
            blocks.append({"kind": "table", "page": page,
                           "text": "\n".join([header] + current)})
            current = []
        current.append(row)
    blocks.append({"kind": "table", "page": page,
                   "text": "\n".join([header] + current) if current else header})
    return blocks


def _group_blocks(lines: list[str], page: int) -> list[dict]:
    """Blocks of one blank-line-separated group, in document order."""
    blocks: list[dict] = []
    paragraph: list[str] = []

    def flush() -> None:
        nonlocal paragraph
        if paragraph:
            blocks.extend(_blocks(paragraph, page))
            paragraph = []

    index = 0
    while index < len(lines):
        line = lines[index]
        if _FOOTNOTE.match(line.strip()):
            flush()
            blocks.extend(_blocks(lines[index:], page, kind="footnote"))
            break
        run = _table_run(lines, index)
        if run is not None:
            flush()
            blocks.extend(_table_blocks(run, page))
            index += len(run)
            continue
        if not paragraph and _is_heading(line):
            blocks.append({"kind": "heading", "page": page, "text": line.strip()})
        else:
            paragraph.append(line)
        index += 1
    flush()
    return blocks


def parse(text: str) -> list[dict]:
    """The document as ordered blocks: heading, paragraph, table, page, footnote.

    A form feed and a marker line both start a new page. A blank line closes a
    group; a group is then read for a footnote, a table run or a heading.
    """
    segments = str(text or "").replace("\r\n", "\n").replace("\r", "\n").split("\f")
    markers = _page_numbers([line for segment in segments
                             for line in segment.split("\n")])
    blocks: list[dict] = []
    page, cursor = 1, 0
    for page_index, segment in enumerate(segments):
        if page_index:
            page += 1
            blocks.append({"kind": "page", "page": page, "text": ""})
        group: list[str] = []
        for line in segment.split("\n"):
            marker, cursor = markers[cursor], cursor + 1
            if marker is not None:
                blocks.extend(_group_blocks(group, page))
                group, page = [], marker
                blocks.append({"kind": "page", "page": page, "text": ""})
            elif not line.strip():
                blocks.extend(_group_blocks(group, page))
                group = []
            else:
                group.append(line)
        blocks.extend(_group_blocks(group, page))
    return blocks


# ── selection: whole blocks that carry facts before boilerplate ─────────────

def score(block: dict) -> int:
    """How plausibly a block carries a property fact, from shape and cues."""
    text = block["text"]
    return (
        {"table": 4, "heading": 1, "footnote": 1}.get(block["kind"], 0)
        + (4 if _CURRENCY.search(text) else 0)
        + (3 if _MEASURE.search(text) else 0)
        + (2 if _YEAR.search(text) else 0)
        + (2 if len(_DIGITS.findall(text)) >= 3 else 0)
        + (1 if "%" in text else 0)
        + (3 if _FACT_CUE.search(text) else 0)
    )


def _choose(blocks: list[dict], sizes: list[int], budget: int) -> set[int]:
    """The indexes of whole blocks shown within `budget`.

    The first and last content blocks are anchors (a title, a cover, a closing
    note), so an over-budget document drops its *middle* — normally boilerplate —
    rather than its ends. The rest is filled by evidence score, ties by document
    order, so two runs over the same document choose the same blocks. A kept
    block also keeps its nearest heading and its page marker.
    """
    keep: set[int] = set()
    content = [i for i, block in enumerate(blocks) if block["kind"] != "page"]
    if not content:
        return keep
    remaining = budget
    anchors = [content[0]] + ([content[-1]] if content[-1] != content[0] else [])
    for index in anchors + sorted(range(len(blocks)),
                                  key=lambda i: (-score(blocks[i]), i)):
        if index not in keep and blocks[index]["kind"] != "page" \
                and sizes[index] <= remaining:
            keep.add(index)
            remaining -= sizes[index]
    for index in sorted(keep):
        for candidate in range(index - 1, -1, -1):
            if blocks[candidate]["page"] != blocks[index]["page"]:
                break
            if blocks[candidate]["kind"] == "heading" and candidate not in keep:
                if sizes[candidate] <= remaining:
                    keep.add(candidate)
                    remaining -= sizes[candidate]
                break
    pages = {blocks[index]["page"] for index in keep}
    for index, block in enumerate(blocks):
        if block["kind"] == "page" and block["page"] in pages \
                and sizes[index] <= remaining:
            keep.add(index)
            remaining -= sizes[index]
    return keep


def _render_block(block: dict) -> str:
    if block["kind"] == "page":
        return PAGE_LABEL.format(page=block["page"])
    label = {"table": TABLE_LABEL, "footnote": NOTE_LABEL}.get(block["kind"])
    return f"{label}\n{block['text']}" if label else block["text"]


def _preview(text: str, limit: int = 60) -> str:
    flat = " ".join(text.split())
    return flat if len(flat) <= limit else flat[:limit] + "…"


def render(text: str, *, budget: int, reason: str = "budget") -> dict:
    """The rendered excerpt and the coverage record for one document.

    Returns `{excerpt, chars_total, chars_shown, blocks_shown, blocks_total,
    omitted_sections, truncated, render_version}`. `reason` labels the omission
    of a whole document (`budget` or `document_limit`).
    """
    raw = str(text or "").replace("\r\n", "\n").replace("\r", "\n")
    blocks = parse(raw)
    parts = [_render_block(block) for block in blocks]
    sizes = [len(part) + _BLOCK_OVERHEAD for part in parts]
    keep = set(range(len(blocks))) if sum(sizes) <= budget \
        else _choose(blocks, sizes, max(0, budget))

    pieces: list[str] = []
    omitted: list[dict] = []
    rest = {"blocks": 0, "chars": 0}
    gap = False
    for index, block in enumerate(blocks):
        if index in keep:
            if gap and pieces:
                pieces.append(OMITTED_LABEL)
                gap = False
            pieces.append(parts[index])
            continue
        gap = True
        if len(omitted) < MAX_OMITTED_ENTRIES:
            omitted.append({"block": index, "kind": block["kind"],
                            "page": block["page"], "chars": len(parts[index]),
                            "preview": _preview(block["text"])})
        else:
            rest["blocks"] += 1
            rest["chars"] += len(parts[index])
    if gap and pieces:
        pieces.append(OMITTED_LABEL)
    if blocks and not keep:
        # A document never shown (past the per-review limit) is one omission,
        # not one entry per block.
        omitted = [{"block": None, "kind": "summary", "page": None,
                    "chars": sum(len(part) for part in parts),
                    "blocks": len(blocks),
                    "preview": f"the document was not shown under the {reason} limit"}]
    elif rest["blocks"]:
        omitted.append({"block": None, "kind": "summary", "page": None,
                        "chars": rest["chars"], "blocks": rest["blocks"],
                        "preview": "further blocks omitted under the limit"})

    return {
        "excerpt": "\n\n".join(piece for piece in pieces if piece),
        "chars_total": len(raw),
        "chars_shown": sum(len(parts[index]) for index in keep
                           if blocks[index]["kind"] != "page"),
        "blocks_total": len(blocks),
        "blocks_shown": len([i for i in keep if blocks[i]["kind"] != "page"]),
        "omitted_sections": omitted,
        "truncated": bool(omitted),
        "render_version": RENDER_VERSION,
    }


def render_windows(text: str, terms: list[str], *, budget: int,
                   context_blocks: int = 3) -> dict:
    """Render term-bearing blocks and nearby context in document order.

    A table is already represented as a header-attached block by :func:`parse`,
    so selecting a matching row retains its header. A budget can omit whole
    windows, but never reorders the windows that it does show.
    """
    raw = str(text or "").replace("\r\n", "\n").replace("\r", "\n")
    blocks = parse(raw)
    normalized_terms = []
    for term in terms or []:
        term = str(term or "").strip()
        if term and term.casefold() not in {t.casefold() for t in normalized_terms}:
            normalized_terms.append(term)

    hits: list[dict] = []
    for index, block in enumerate(blocks):
        for term in normalized_terms:
            if re.search(re.escape(term), block.get("text", ""), re.IGNORECASE):
                heading = next(
                    (blocks[pos]["text"] for pos in range(index, -1, -1)
                     if blocks[pos].get("kind") == "heading"
                     and blocks[pos].get("page") == block.get("page")),
                    None,
                )
                hits.append({"block_index": index, "term": term, "heading": heading})

    radius = max(0, int(context_blocks))
    ranges = []
    for hit in hits:
        lo = max(0, hit["block_index"] - radius)
        hi = min(len(blocks) - 1, hit["block_index"] + radius)
        if ranges and lo <= ranges[-1][1] + 1:
            ranges[-1] = (ranges[-1][0], max(ranges[-1][1], hi))
        else:
            ranges.append((lo, hi))

    parts = [_render_block(block) for block in blocks]
    selected = []
    used = 0
    for lo, hi in ranges:
        window = "\n\n".join(parts[lo:hi + 1])
        if selected and used + len(window) + len(OMITTED_LABEL) + 2 > budget:
            continue
        if not selected and len(window) > budget:
            # Preserve the claim-bearing block, even if its surrounding context
            # must be omitted to fit.
            matching = [hit["block_index"] for hit in hits
                        if lo <= hit["block_index"] <= hi]
            if matching:
                window = parts[matching[0]]
                if len(window) > budget:
                    window = window[:max(0, budget)]
        selected.append((lo, hi, window))
        used += len(window) + (len(OMITTED_LABEL) + 2 if len(selected) > 1 else 0)

    excerpts = []
    previous_hi = None
    shown_indexes = set()
    for lo, hi, window in selected:
        if previous_hi is not None and lo > previous_hi + 1:
            excerpts.append(OMITTED_LABEL)
        excerpts.append(window)
        shown_indexes.update(range(lo, hi + 1))
        previous_hi = hi

    # Report only occurrences in windows that were actually rendered.
    windows = [hit for hit in hits if hit["block_index"] in shown_indexes]
    excerpt = "\n\n".join(item for item in excerpts if item)
    return {
        "excerpt": excerpt,
        "windows": windows,
        "chars_total": len(raw),
        "chars_shown": sum(len(parts[i]) for i in shown_indexes),
        "truncated": len(shown_indexes) < len(blocks),
    }
