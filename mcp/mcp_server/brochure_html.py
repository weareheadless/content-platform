# -*- coding: utf-8 -*-
"""Brochure-style HTML formatting for Webflow rich-text sections.

The investment memo already renders as a designed report. These helpers give
the Overview, amenities, and neighborhood sections the same visual language
without changing the source-grounded copy they receive.
"""
from __future__ import annotations

import html
import re

from bs4 import BeautifulSoup, NavigableString, Tag

_FONT = "-apple-system, BlinkMacSystemFont, 'Segoe UI', Roboto, Helvetica, Arial, sans-serif"
_ACCENT = "#ff6314"
_INK = "#0f172a"
_MUTED = "#475569"
_BORDER = "#e2e8f0"
_SURFACE = "#f8fafc"


def _text(tag: Tag) -> str:
    return " ".join(tag.get_text(" ", strip=True).split())


def _container(kind: str, inner: str) -> str:
    return (
        f'<div data-mcp-brochure="{kind}" style="font-family:{_FONT};'
        f"font-size:16px;line-height:1.7;color:{_MUTED};background:#ffffff;"
        f"padding:28px;border:1px solid {_BORDER};border-radius:12px;"
        f'box-sizing:border-box;margin-bottom:2em;">{inner}</div>'
    )


def _kicker(value: str) -> str:
    return (
        f'<div style="font-size:11px;letter-spacing:2px;text-transform:uppercase;'
        f'color:{_ACCENT};font-weight:800;margin-bottom:8px;">{html.escape(value)}</div>'
    )


def _title(value: str) -> str:
    return (
        f'<h2 style="font-family:{_FONT};font-size:26px;line-height:1.2;'
        f'color:{_INK};margin:0 0 14px;font-weight:800;">{html.escape(value)}</h2>'
    )


def _lead(value: str) -> str:
    return (
        f'<p style="font-size:16px;line-height:1.7;color:{_MUTED};'
        f'border-left:4px solid {_ACCENT};padding-left:18px;margin:0 0 24px;">'
        f"{html.escape(value)}</p>"
    )


def _paragraph(value: str) -> str:
    return (
        f'<p style="font-size:15px;line-height:1.7;color:{_MUTED};margin:0 0 14px;">'
        f"{html.escape(value)}</p>"
    )


def _section(value: str) -> str:
    return (
        f'<h3 style="font-size:13px;letter-spacing:1.5px;text-transform:uppercase;'
        f'color:{_INK};font-weight:800;border-bottom:1px solid {_BORDER};'
        f'padding-bottom:8px;margin:28px 0 16px;">{html.escape(value)}</h3>'
    )


def _grid(items: list[str], *, min_width: int = 190) -> str:
    return (
        f'<div style="display:grid;grid-template-columns:repeat(auto-fit,minmax({min_width}px,1fr));'
        f'gap:12px;">{"".join(items)}</div>'
    )


def _fact_tile(label: str, value: str) -> str:
    return (
        f'<div style="background:{_SURFACE};border:1px solid {_BORDER};'
        f'border-radius:10px;padding:14px 16px;">'
        f'<div style="font-size:10px;letter-spacing:1.4px;text-transform:uppercase;'
        f'color:#64748b;font-weight:800;margin-bottom:4px;">{html.escape(label)}</div>'
        f'<div style="font-size:18px;line-height:1.3;color:{_INK};font-weight:800;">'
        f"{html.escape(value)}</div></div>"
    )


def _feature_card(title: str, body: str, emoji: str = "") -> str:
    icon = (
        f'<span style="font-size:20px;line-height:1;margin-right:9px;">{html.escape(emoji)}</span>'
        if emoji else ""
    )
    body_html = (
        f'<div style="font-size:14px;line-height:1.6;color:{_MUTED};">{html.escape(body)}</div>'
        if body else ""
    )
    return (
        f'<div style="background:#ffffff;border:1px solid {_BORDER};border-radius:10px;'
        f'padding:16px;box-shadow:0 1px 2px rgba(15,23,42,.04);">'
        f'<div style="display:flex;align-items:flex-start;margin-bottom:7px;">{icon}'
        f'<div style="font-size:15px;line-height:1.3;color:{_INK};font-weight:800;">'
        f"{html.escape(title)}</div></div>{body_html}</div>"
    )


def _link(href: str | None, label: str) -> str:
    safe = str(href or "").strip()
    if not re.match(r"^https?://", safe, re.I):
        return html.escape(label)
    return (
        f'<a href="{html.escape(safe, quote=True)}" target="_blank" '
        f'rel="noopener noreferrer" style="color:{_INK};font-weight:800;'
        f'text-decoration:none;border-bottom:1px solid {_ACCENT};">'
        f"{html.escape(label)}</a>"
    )


def _split_emoji(value: str) -> tuple[str, str]:
    value = value.strip()
    match = re.match(r"^([^\w\s]+)\s+(.*)$", value, flags=re.UNICODE)
    if match and not re.match(r"^[A-Za-zÁÉÍÓÚáéíóúÑñ]", match.group(1)):
        return match.group(1), match.group(2).strip()
    return "", value


def _list_items(value: Tag) -> list[dict]:
    items = []
    for li in value.find_all("li"):
        full = _text(li)
        if not full:
            continue
        emoji, rest = _split_emoji(full)
        strong = li.find("strong")
        label = _text(strong).rstrip(":") if strong else ""
        body = rest
        if label and body.casefold().startswith(label.casefold()):
            body = body[len(label):].lstrip(": ").strip()
        anchor = li.find("a")
        href = anchor.get("href") if anchor else None
        if anchor and not label:
            label = _text(anchor)
            if body.casefold().startswith(label.casefold()):
                body = body[len(label):].lstrip("-–—: ").strip()
        if not label:
            label, _, body = body.partition(" - ")
            label = label.strip() or full
            body = body.strip()
        items.append({
            "emoji": emoji, "title": label.strip(), "body": body.strip(),
            "href": href,
        })
    return items


def _fact_rows(value: Tag) -> list[tuple[str, str]]:
    rows = []
    for li in value.find_all("li"):
        strong = li.find("strong")
        if strong:
            label = _text(strong).rstrip(":")
            full = _text(li)
            val = full[len(label):].lstrip(": ").strip() if full.startswith(label) else full
        else:
            label, _, val = _text(li).partition(":")
            label, val = label.strip(), val.strip()
        if label and val:
            rows.append((label, val))
    return rows


def _is_formatted(value: str) -> bool:
    text = str(value or "")
    return (
        "data-mcp-brochure=" in text
        or "padding:28px;border:1px solid #e2e8f0;border-radius:12px" in text
    )


def format_overview_html(value: str, *, facts: list[tuple[str, str]] | None = None) -> str:
    """Turn the source-grounded overview into a designed property brochure."""
    if not value or not str(value).strip() or _is_formatted(value):
        return value
    soup = BeautifulSoup(str(value), "html.parser")
    title = "Property Overview"
    lead_parts: list[str] = []
    sections: list[dict] = []
    current: dict | None = None

    for child in soup.contents:
        if isinstance(child, NavigableString):
            text = " ".join(str(child).split())
            if text:
                if current is None:
                    lead_parts.append(text)
                else:
                    current["paragraphs"].append(text)
            continue
        if not isinstance(child, Tag):
            continue
        name = child.name.lower()
        if name in {"h1", "h2"}:
            title = _text(child) or title
        elif name == "h3":
            current = {"title": _text(child), "paragraphs": [], "items": []}
            sections.append(current)
        elif name == "p":
            text = _text(child)
            if not text:
                continue
            if current is None:
                lead_parts.append(text)
            else:
                current["paragraphs"].append(text)
        elif name in {"ul", "ol"}:
            items = _list_items(child)
            if current is None:
                current = {"title": "At a glance", "paragraphs": [], "items": []}
                sections.append(current)
            current["items"].extend(items)

    parsed_facts = list(facts or [])
    body_sections = []
    location_sections = []
    for section in sections:
        heading = section["title"]
        if heading.casefold().startswith("property facts"):
            if not parsed_facts:
                parsed_facts = _fact_rows_from_items(section["items"])
            continue
        if "location" in heading.casefold():
            location_sections.append(section)
        else:
            body_sections.append(section)

    parts = [_kicker("Property Overview"), _title(title)]
    if lead_parts:
        parts.append(_lead(lead_parts[0]))
        parts.extend(_paragraph(part) for part in lead_parts[1:])
    if parsed_facts:
        parts.append(_section("At a glance"))
        parts.append(_grid([_fact_tile(label, val) for label, val in parsed_facts]))
    for section in body_sections:
        parts.append(_section(section["title"]))
        parts.extend(_paragraph(part) for part in section["paragraphs"])
        if section["items"]:
            parts.append(_grid([_feature_card(
                item["title"], item["body"] or item["title"], item["emoji"],
            ) for item in section["items"]]))
    for section in location_sections:
        parts.append(_section(section["title"]))
        parts.extend(_paragraph(part) for part in section["paragraphs"])
    return _container("overview", "".join(parts))


def _fact_rows_from_items(items: list[dict]) -> list[tuple[str, str]]:
    rows = []
    for item in items:
        label = str(item.get("title") or "").rstrip(":")
        value = str(item.get("body") or "").strip()
        if label and value:
            rows.append((label, value))
    return rows


def format_amenities_html(value: str, *, title: str, kicker: str = "Amenities") -> str:
    """Render an amenity or feature list as a responsive card grid."""
    if not value or not str(value).strip() or _is_formatted(value):
        return value
    soup = BeautifulSoup(str(value), "html.parser")
    items = _list_items(soup)
    if items:
        cards = [
            _feature_card(item["title"], item["body"], item["emoji"])
            for item in items
        ]
        inner = _kicker(kicker) + _title(title) + _grid(cards, min_width=220)
        return _container("amenities", inner)
    paragraphs = [_text(tag) for tag in soup.find_all("p") if _text(tag)]
    if not paragraphs:
        text = _text(soup)
        paragraphs = [text] if text else []
    inner = _kicker(kicker) + _title(title)
    if paragraphs:
        inner += _lead(paragraphs[0])
        inner += "".join(_paragraph(part) for part in paragraphs[1:])
    return _container("amenities", inner)


def _top_level_content(soup: BeautifulSoup) -> list:
    return [
        child for child in soup.contents
        if isinstance(child, Tag) or (
            isinstance(child, NavigableString) and str(child).strip()
        )
    ]


def _neighborhood_section_content(h3: Tag) -> tuple[list[str], list[dict]]:
    paragraphs: list[str] = []
    items: list[dict] = []
    buffer: list[str] = []

    def flush() -> None:
        text = " ".join(" ".join(buffer).split())
        if text:
            paragraphs.append(text)
        buffer.clear()

    for sibling in h3.next_siblings:
        if isinstance(sibling, Tag) and sibling.name.lower() == "h3":
            break
        if isinstance(sibling, Tag) and sibling.name.lower() in {"ul", "ol"}:
            flush()
            items.extend(_list_items(sibling))
        elif isinstance(sibling, Tag) and sibling.name.lower() == "p":
            flush()
            text = _text(sibling)
            if text:
                paragraphs.append(text)
        elif isinstance(sibling, Tag) and sibling.name.lower() == "br":
            continue
        elif isinstance(sibling, Tag):
            # Inline tags such as <strong>, <em>, and <a>.
            text = _text(sibling)
            if text:
                buffer.append(text)
        elif isinstance(sibling, NavigableString):
            text = " ".join(str(sibling).split())
            if text:
                buffer.append(text)
    flush()
    return paragraphs, items


def format_neighborhood_html(value: str, *, title: str = "The Neighborhood") -> str:
    """Render the neighborhood narrative and POIs as a designed location guide."""
    if not value or not str(value).strip() or _is_formatted(value):
        return value
    soup = BeautifulSoup(str(value), "html.parser")
    first_h3 = soup.find("h3")
    if first_h3 is not None:
        # find_all_previous returns closest-first; restore document order.
        lead = " ".join(
            str(text).strip()
            for text in reversed(list(first_h3.find_all_previous(string=True)))
            if str(text).strip()
        )
    else:
        lead = _text(soup)

    parts = [_kicker("Location"), _title(title)]
    if lead:
        parts.append(_lead(lead))
    for h3 in soup.find_all("h3"):
        paragraphs, items = _neighborhood_section_content(h3)
        parts.append(_section(_text(h3)))
        parts.extend(_paragraph(part) for part in paragraphs)
        if items:
            cards = []
            for item in items:
                label = _link(item.get("href"), item["title"])
                body = item["body"] or ""
                icon = (
                    f'<span style="font-size:20px;line-height:1;margin-right:9px;">'
                    f'{html.escape(item["emoji"])}</span>'
                    if item.get("emoji") else ""
                )
                body_html = (
                    f'<div style="font-size:14px;line-height:1.6;color:{_MUTED};">'
                    f"{html.escape(body)}</div>" if body else ""
                )
                cards.append(
                    f'<div style="background:#ffffff;border:1px solid {_BORDER};'
                    f'border-radius:10px;padding:16px;box-shadow:0 1px 2px rgba(15,23,42,.04);">'
                    f'<div style="display:flex;align-items:flex-start;margin-bottom:7px;">{icon}'
                    f'<div style="font-size:15px;line-height:1.35;color:{_INK};'
                    f'font-weight:800;">{label}</div></div>{body_html}</div>'
                )
            parts.append(_grid(cards, min_width=230))
    return _container("neighborhood", "".join(parts))
