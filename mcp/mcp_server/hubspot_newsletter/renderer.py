"""Safe, email-compatible HTML fragments for the newsletter modules.

Everything interpolated here is escaped. The renderer produces fragments for a
single module slot; it never assembles or replaces the whole email, so the
HubSpot layout, styling, and header/footer stay untouched.
"""

from __future__ import annotations

from html import escape

from . import brand
from .models import ArticleItem, ListingItem

_HEADING = (
    f'font-family: {brand.HEADING_FONT}; color: {brand.TEXT}; margin: 0 0 6px;'
)
_BODY = (
    f'font-family: {brand.BODY_FONT}; font-size: 15px; line-height: 165%; '
    f'color: {brand.TEXT}; margin: 0;'
)


def _paragraph(text: str, extra: str = "") -> str:
    return f'<p style="{_BODY} {extra}">{escape(text)}</p>'


EYEBROW_STYLE = (
    f'font-family: {brand.BODY_FONT}; font-size: 10px; font-weight: bold; '
    f'letter-spacing: 2.4px; text-transform: uppercase; color: {brand.EYEBROW}; '
    'margin: 0 0 10px;'
)


def eyebrow(text: str) -> str:
    return f'<p style="{EYEBROW_STYLE}">{escape(text)}</p>'


def render_headline(text: str, label: str = "Riviera Maya · Market intelligence") -> str:
    return (
        eyebrow(label) +
        f'<h1 style="font-family: {brand.HEADING_FONT}; font-size: 30px; line-height: 128%; '
        f'letter-spacing: -0.4px; color: {brand.ACCENT}; margin: 0;">{escape(text)}</h1>'
    )


def render_intro(text: str) -> str:
    """Intro is prose; blank lines become paragraphs."""
    blocks = [b.strip() for b in (text or "").split("\n\n") if b.strip()]
    if not blocks:
        return ""
    body = "".join(
        f'<p style="font-family: {brand.BODY_FONT}; font-size: 15px; line-height: 175%; '
        f'color: {brand.TEXT}; margin: 0 0 10px;">{escape(b)}</p>'
        for b in blocks
    )
    return body


def render_body(text: str) -> str:
    """The argument, as continuous prose in Susi's voice."""
    if not text:
        return ""
    blocks = [b.strip() for b in text.split("\n\n") if b.strip()]
    return "".join(
        f'<p style="font-family: {brand.BODY_FONT}; font-size: 15px; line-height: 175%; '
        f'color: {brand.TEXT}; margin: 0 0 12px;">{escape(b)}</p>' for b in blocks)


def render_cta_line(text: str) -> str:
    return (
        f'<h2 style="font-family: {brand.HEADING_FONT}; font-size: 21px; line-height: 135%; '
        f'letter-spacing: -0.2px; color: {brand.ACCENT}; margin: 0 0 4px;">{escape(text)}</h2>'
    )


def render_listing(item: ListingItem) -> str:
    facts = " &middot; ".join(
        part for part in (escape(item.price) if item.price else "",
                          escape(item.location) if item.location else "")
        if part
    )
    meta = (f'<p style="font-family: {brand.BODY_FONT}; font-size: 12px; '
            f'letter-spacing: 1.6px; text-transform: uppercase; '
            f'color: {brand.ACCENT_SOFT}; margin: 0 0 8px;">{facts}</p>') if facts else ""
    description = _paragraph(item.description) if item.description else ""
    return (
        eyebrow(brand.LISTING_EYEBROW) +
        f'<h3 style="{_HEADING} font-size: 21px; line-height: 132%; '
        f'letter-spacing: -0.2px;">{escape(item.title)}</h3>{meta}{description}'
    )


def render_article(item: ArticleItem) -> str:
    summary = _paragraph(item.summary) if item.summary else ""
    return (
        f'<h3 style="{_HEADING} font-size: 20px; line-height: 134%; '
        f'letter-spacing: -0.2px;">{escape(item.title)}</h3>{summary}'
    )


def render_articles_heading(text: str = "Market intel") -> str:
    return (
        eyebrow(brand.ARTICLE_EYEBROW) +
        f'<h2 style="font-family: {brand.HEADING_FONT}; font-size: 24px; line-height: 130%; '
        f'letter-spacing: -0.3px; color: {brand.ACCENT}; margin: 0;">{escape(text)}</h2>'
    )


def clean_alt(text: str, fallback: str) -> str:
    alt = " ".join((text or "").split())
    return (alt or fallback)[:180]
