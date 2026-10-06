"""Bounded, content-only HTML for the City Intelligence package.

The city template owns layout, typography, metrics, and cards.  This module
only turns grounded research prose into small semantic fragments and keeps the
two Rich Text market-force fallbacks as lists.  It has no Webflow, Gemini, or
snapshot dependencies so it can be tested at the package boundary.
"""
from __future__ import annotations

from html.parser import HTMLParser
import html
import re
from typing import Any, Iterable, Mapping


FRAGMENT_KEYS = (
    "market_thesis_html",
    "investment_position_html",
    "deep_market_context_html",
    "regulatory_outlook_html",
    "methodology_html",
)

# These are presentation bounds, not minimum-content requirements.  A missing
# research field must remain empty rather than being filled with invented copy.
FRAGMENT_LIMITS = {
    "market_thesis_html": {
        "max_chars": 4000,
        "max_paragraphs": 2,
    },
    "investment_position_html": {
        "max_chars": 2500,
        "max_paragraphs": 1,
        "max_list_items": 3,
    },
    "deep_market_context_html": {
        "max_chars": 16000,
        "max_words": 1500,
    },
    "regulatory_outlook_html": {
        "max_chars": 7000,
        "max_paragraphs": 4,
    },
    "methodology_html": {
        "max_chars": 4000,
        "max_paragraphs": 4,
    },
}

class FragmentValidationError(ValueError):
    """Raised when a fragment cannot satisfy the content contract."""

    def __init__(self, issues: Iterable[Mapping[str, Any]]):
        self.issues = [dict(issue) for issue in issues]
        message = "; ".join(
            str(issue.get("message") or issue.get("code") or "invalid fragment")
            for issue in self.issues
        ) or "invalid city intelligence fragment"
        super().__init__(message)


def _clean_text(value: Any) -> str | None:
    if value is None:
        return None
    text = re.sub(r"\s+", " ", str(value)).strip()
    return text or None


def _first(mapping: Mapping[str, Any], *keys: str) -> Any:
    for key in keys:
        if key in mapping and mapping[key] is not None:
            return mapping[key]
    return None


def _values(value: Any) -> list[Any]:
    if value is None:
        return []
    if isinstance(value, str):
        return [value]
    if isinstance(value, Mapping):
        return []
    try:
        return list(value)
    except TypeError:
        return [value]


def _source_id(value: Any) -> str | None:
    text = _clean_text(value)
    if not text:
        return None
    # Source IDs are identifiers, not prose.  Collapsing control whitespace
    # keeps the marker on one line while html.escape handles other characters.
    return re.sub(r"[\r\n\t]+", " ", text)


def _source_map(sources: Iterable[Mapping[str, Any]]) -> dict[str, str]:
    result: dict[str, str] = {}
    for source in sources:
        if not isinstance(source, Mapping):
            continue
        source_id = _source_id(
            _first(source, "internal_id", "source_id", "id")
        )
        url = _clean_text(
            _first(source, "public_url", "url", "link", "uri")
        )
        if source_id and url:
            result[url.rstrip("/")] = source_id
    return result


def _claim_details(
    value: Any,
    *,
    sources: Iterable[Mapping[str, Any]] = (),
) -> tuple[str | None, list[str], list[Any]]:
    if isinstance(value, Mapping):
        text = _first(value, "html", "text", "claim", "content", "summary")
        raw_ids = _first(value, "source_ids", "evidence_ids")
        raw_urls = _first(value, "source_urls", "urls")
        actions = value.get("actions") or value.get("recommended_actions") or []
    else:
        text = value
        raw_ids = []
        raw_urls = []
        actions = []

    ids: list[str] = []
    for raw_id in _values(raw_ids):
        source_id = _source_id(raw_id)
        if source_id and source_id not in ids:
            ids.append(source_id)

    source_by_url = _source_map(sources)
    for raw_url in _values(raw_urls):
        source_id = source_by_url.get(str(raw_url).strip().rstrip("/"))
        if source_id and source_id not in ids:
            ids.append(source_id)

    return _clean_text(text), ids, _values(actions)


class _FragmentSanitizer(HTMLParser):
    """Keep semantic fragment markup and discard layout/script markup."""

    _ALLOWED_TAGS = frozenset(
        {"p", "br", "strong", "b", "em", "i", "ul", "ol", "li", "a", "sup"}
    )
    _DROP_CONTENT_TAGS = frozenset(
        {
            "script",
            "style",
            "iframe",
            "object",
            "embed",
            "svg",
            "form",
            "input",
            "textarea",
            "select",
            "option",
            "button",
            "video",
            "audio",
            "canvas",
            "template",
        }
    )

    def __init__(self) -> None:
        super().__init__(convert_charrefs=True)
        self.parts: list[str] = []
        self.dropped_tags: list[str] = []
        self._drop_depth = 0

    def handle_starttag(self, tag: str, attrs: list[tuple[str, str | None]]) -> None:
        tag = tag.lower()
        if self._drop_depth:
            if tag in self._DROP_CONTENT_TAGS:
                self._drop_depth += 1
            return
        if tag in self._DROP_CONTENT_TAGS:
            self.dropped_tags.append(tag)
            self._drop_depth = 1
            return
        if tag not in self._ALLOWED_TAGS:
            self.dropped_tags.append(tag)
            return
        if tag == "br":
            self.parts.append("<br>")
            return
        if tag == "a":
            raw_href = dict(attrs).get("href") or ""
            href = raw_href.strip()
            if href and not re.match(r"^(?:https?://|/|#)", href, flags=re.I):
                href = ""
            href_attr = f' href="{html.escape(href, quote=True)}"' if href else ""
            self.parts.append(f"<a{href_attr}>")
            return
        # Source markers are deliberately textual (inside <sup>) so the
        # resulting Rich Text remains portable and has no ID-bearing attrs.
        self.parts.append(f"<{tag}>")

    def handle_startendtag(
        self, tag: str, attrs: list[tuple[str, str | None]]
    ) -> None:
        self.handle_starttag(tag, attrs)
        if tag.lower() == "br":
            return
        self.handle_endtag(tag)

    def handle_endtag(self, tag: str) -> None:
        tag = tag.lower()
        if self._drop_depth:
            if tag in self._DROP_CONTENT_TAGS:
                self._drop_depth -= 1
            return
        if tag in self._ALLOWED_TAGS and tag != "br":
            self.parts.append(f"</{tag}>")

    def handle_data(self, data: str) -> None:
        if not self._drop_depth:
            self.parts.append(html.escape(data, quote=False))

    def result(self) -> str:
        return "".join(self.parts).strip()


def sanitize_fragment(value: Any) -> tuple[str, list[str]]:
    """Return safe semantic HTML and the tags removed during sanitization."""
    parser = _FragmentSanitizer()
    parser.feed(str(value or ""))
    parser.close()
    return parser.result(), sorted(set(parser.dropped_tags))


def _clean_fragment(value: Any) -> tuple[str, list[str]]:
    if value is None:
        return "", []
    return sanitize_fragment(value)


def _append_source_markers(fragment: str, source_ids: Iterable[str]) -> str:
    markers = "".join(
        f" <sup>[source:{html.escape(source_id, quote=False)}]</sup>"
        for source_id in source_ids
    )
    if not markers:
        return fragment
    closing_paragraph = fragment.rfind("</p>")
    if closing_paragraph >= 0:
        return (
            fragment[:closing_paragraph]
            + markers
            + fragment[closing_paragraph:]
        )
    return fragment + markers


def _semanticize(value: Any, *, sources: Iterable[Mapping[str, Any]] = ()) -> tuple[str, list[str]]:
    text, source_ids, _ = _claim_details(value, sources=sources)
    if not text:
        return "", []
    sanitized, dropped = _clean_fragment(text)
    if not sanitized:
        return "", dropped
    if not re.search(r"<(?:p|ul|ol)>", sanitized, flags=re.I):
        sanitized = f"<p>{sanitized}</p>"
    return _append_source_markers(sanitized, source_ids), dropped


def _tag_count(fragment: str, tag: str) -> int:
    return len(re.findall(rf"<{tag}(?:\s|>)", fragment, flags=re.I))


def _word_count(fragment: str) -> int:
    text = re.sub(r"<[^>]+>", " ", fragment)
    text = html.unescape(text)
    return len(re.findall(r"\b[\w'-]+\b", text, flags=re.UNICODE))


def _fragment_markup_issues(name: str, value: str) -> list[dict[str, Any]]:
    issues: list[dict[str, Any]] = []
    sanitized, dropped = sanitize_fragment(value)
    del sanitized
    if dropped:
        issues.append(
            {
                "code": "forbidden_fragment_markup",
                "field": name,
                "tags": dropped,
                "message": f"{name} contains forbidden or layout tags",
            }
        )
    if re.search(
        r"\s(?:style|class|id|on[a-z0-9_-]+)\s*=", value, flags=re.I
    ):
        issues.append(
            {
                "code": "forbidden_fragment_attribute",
                "field": name,
                "message": f"{name} contains a forbidden HTML attribute",
            }
        )
    return issues


def validate_fragment_set(fragments: Mapping[str, Any]) -> list[dict[str, Any]]:
    """Return deterministic contract issues for a fragment mapping."""
    issues: list[dict[str, Any]] = []
    for name in FRAGMENT_KEYS:
        if name not in fragments:
            issues.append(
                {
                    "code": "fragment_missing",
                    "field": name,
                    "message": f"{name} is required",
                }
            )
            continue
        value = fragments[name]
        if not isinstance(value, str):
            issues.append(
                {
                    "code": "fragment_type",
                    "field": name,
                    "message": f"{name} must be text",
                }
            )
            continue
        if not value:
            continue

        issues.extend(_fragment_markup_issues(name, value))
        limits = FRAGMENT_LIMITS[name]
        if len(value) > limits["max_chars"]:
            issues.append(
                {
                    "code": "fragment_too_long",
                    "field": name,
                    "message": f"{name} exceeds {limits['max_chars']} characters",
                }
            )
        paragraph_limit = limits.get("max_paragraphs")
        if paragraph_limit is not None and _tag_count(value, "p") > paragraph_limit:
            issues.append(
                {
                    "code": "fragment_paragraph_limit",
                    "field": name,
                    "message": f"{name} exceeds {paragraph_limit} paragraphs",
                }
            )
        list_limit = limits.get("max_list_items")
        if list_limit is not None and _tag_count(value, "li") > list_limit:
            issues.append(
                {
                    "code": "fragment_list_limit",
                    "field": name,
                    "message": f"{name} exceeds {list_limit} list items",
                }
            )
        word_limit = limits.get("max_words")
        if word_limit is not None and _word_count(value) > word_limit:
            issues.append(
                {
                    "code": "fragment_word_limit",
                    "field": name,
                    "message": f"{name} exceeds {word_limit} words",
                }
            )
    return issues


def validate_force_fragment_set(
    force_fragments: Mapping[str, Any],
) -> list[dict[str, Any]]:
    """Validate the optional Rich Text serialization of market forces."""
    issues: list[dict[str, Any]] = []
    for name in ("tailwinds", "headwinds"):
        if name not in force_fragments:
            continue
        value = force_fragments[name]
        field = f"force_fragments.{name}"
        if not isinstance(value, str):
            issues.append(
                {
                    "code": "force_fragment_type",
                    "field": field,
                    "message": f"{field} must be text",
                }
            )
            continue
        if not value:
            continue
        issues.extend(_fragment_markup_issues(field, value))
    return issues


def render_semantic_claim_list(
    claims: Any,
    *,
    sources: Iterable[Mapping[str, Any]] = (),
    max_items: int | None = None,
) -> str | None:
    """Serialize research claims as a provenance-aware ``<ul>``.

    Lists are complete by default.  Callers may still pass ``max_items`` for
    intentionally bounded secondary lists such as recommended actions.
    """
    if not isinstance(claims, (list, tuple)):
        return None
    items: list[str] = []
    selected = claims if max_items is None else claims[: max(0, max_items)]
    for claim in selected:
        text, source_ids, _ = _claim_details(claim, sources=sources)
        if not text:
            continue
        safe_text = html.escape(text, quote=False)
        markers = "".join(
            f" <sup>[source:{html.escape(source_id, quote=False)}]</sup>"
            for source_id in source_ids
        )
        items.append(f"<li>{safe_text}{markers}</li>")
    return f"<ul>{''.join(items)}</ul>" if items else None


def build_semantic_force_lists(
    research_data: Mapping[str, Any],
) -> dict[str, str]:
    """Build complete Rich Text fallback lists without changing forces."""
    raw_sources = research_data.get("sources") or research_data.get("evidence") or []
    sources = raw_sources if isinstance(raw_sources, (list, tuple)) else []
    return {
        key: render_semantic_claim_list(
            research_data.get(key), sources=sources
        )
        or ""
        for key in ("tailwinds", "headwinds")
    }


def build_city_intelligence_fragments(
    research_data: Mapping[str, Any],
) -> dict[str, str]:
    """Build the five independent content fragments from a research packet."""
    if not isinstance(research_data, Mapping):
        raise TypeError("research_data must be a mapping")

    raw_sources = research_data.get("sources") or research_data.get("evidence") or []
    sources = raw_sources if isinstance(raw_sources, (list, tuple)) else []
    aliases = {
        # The legacy aliases are only a migration fallback.  A normalized
        # research packet's explicit fields always win and are never merged.
        "market_thesis_html": (
            "market_thesis_html",
            "market_thesis",
            "exec_summary",
            "macro_analysis",
        ),
        "investment_position_html": (
            "investment_position_html",
            "investment_position",
            "conclusion",
        ),
        "deep_market_context_html": (
            "deep_market_context_html",
            "deep_market_context",
            "research_brief",
            "macro_analysis",
        ),
        "regulatory_outlook_html": (
            "regulatory_outlook_html",
            "regulatory_outlook",
        ),
        "methodology_html": ("methodology_html", "methodology"),
    }

    fragments: dict[str, str] = {}
    for name in FRAGMENT_KEYS:
        value = _first(research_data, *aliases[name])
        if name == "methodology_html" and not value:
            # Methodology is a package contract, not an optional model flourish.
            # Keep the fallback deterministic and explicit about the source
            # boundary instead of allowing a missing model field to create an
            # empty section or invented process claims.
            value = (
                "Structured metrics come from the city snapshot. Qualitative "
                "claims come from grounded research with source provenance. "
                "Missing values remain unreported rather than inferred."
            )
        fragment, _ = _semanticize(value, sources=sources)
        fragments[name] = fragment

        # An explicit action list is optional in the normalized packet.  When
        # present, keep it as the only list allowed in the position fragment.
        if name == "investment_position_html":
            _, _, actions = _claim_details(value, sources=sources)
            if not actions:
                actions = _values(
                    research_data.get("investment_actions")
                    or research_data.get("recommended_actions")
                )
            action_list = render_semantic_claim_list(
                actions, sources=sources, max_items=3
            )
            if action_list:
                fragments[name] = f"{fragment}{action_list}"

    issues = validate_fragment_set(fragments)
    if issues:
        raise FragmentValidationError(issues)

    return fragments


# Short alias for callers that only need the semantic Rich Text fallback.
render_force_list = render_semantic_claim_list
