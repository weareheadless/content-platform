# -*- coding: utf-8 -*-
"""Small HTML/Markdown boundary helpers used by listing writers."""
from __future__ import annotations

import html
import re


_MARKDOWN_BOLD = re.compile(r"\*\*(?!\s)(.+?)(?<!\s)\*\*", re.DOTALL)


def normalize_markdown_bold(value: str | None) -> str:
    """Convert Markdown bold markers in an otherwise-HTML fragment."""
    return _MARKDOWN_BOLD.sub(r"<strong>\1</strong>", value or "")


def unescape_html_entities(value: str | None) -> str:
    """Normalize at most two entity layers from older persisted text."""
    text = value or ""
    for _ in range(2):
        decoded = html.unescape(text)
        if decoded == text:
            break
        text = decoded
    return text


def escape_html_text(value: str | None) -> str:
    """Escape text content without encoding apostrophes as character entities."""
    return html.escape(unescape_html_entities(value), quote=False)


def escape_markdown_text(value: str | None) -> str:
    """Escape plain text, then render its Markdown bold markers as HTML."""
    return normalize_markdown_bold(escape_html_text(value))
