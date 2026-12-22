# -*- coding: utf-8 -*-
"""Small HTML/Markdown boundary helpers used by listing writers."""
from __future__ import annotations

import html
import re


_MARKDOWN_BOLD = re.compile(r"\*\*(?!\s)(.+?)(?<!\s)\*\*", re.DOTALL)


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

