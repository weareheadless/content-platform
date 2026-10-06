"""Controlled semantic HTML renderer for the generated city brochure.

The renderer owns markup, not layout.  Webflow supplies the CSS and template
shell; the weekly job supplies bounded content fragments and editorial listing
dossiers.  All values are escaped before interpolation and the resulting HTML
is checked against the brochure contract before it can reach the adapter.
"""
from __future__ import annotations

from datetime import datetime, timezone
from html import escape
from html.parser import HTMLParser
import re
from typing import Any, Iterable, Mapping
from urllib.parse import urlparse

from .city_intelligence_fragments import sanitize_fragment
from .city_brochure_presentation import build_presentation_model


BROCHURE_FRAGMENT_KEYS = (
    "neighborhood_brochure_html",
    "investor_shortlist_html",
    "evidence_ledger_html",
)

ALLOWED_TAGS = frozenset(
    {
        "section",
        "article",
        "header",
        "div",
        "p",
        "h2",
        "h3",
        "h4",
        "ul",
        "ol",
        "li",
        "figure",
        "figcaption",
        "picture",
        "source",
        "img",
        "a",
        "span",
        "strong",
        "em",
        "time",
        "small",
    }
)
ALLOWED_ATTRIBUTES = frozenset(
    {
        "class",
        "data-ci-section",
        "data-listing-id",
        "data-change",
        "data-rank",
        "data-neighborhood",
        "data-category",
        "href",
        "src",
        "srcset",
        "alt",
        "width",
        "height",
        "loading",
        "datetime",
        "rel",
    }
)
DEFAULT_ALLOWED_HOSTS = frozenset({"casamigo.net", "www.casamigo.net"})
MAX_RECENT_ARTICLE_DAYS = 30


class BrochureHtmlError(ValueError):
    """Raised when rendered brochure HTML violates the content contract."""

    def __init__(self, issues: Iterable[Mapping[str, Any]]):
        self.issues = [dict(issue) for issue in issues]
        message = "; ".join(
            str(issue.get("message") or issue.get("code") or "invalid brochure HTML")
            for issue in self.issues
        ) or "invalid brochure HTML"
        super().__init__(message)


def _text(value: Any) -> str:
    return re.sub(r"\s+", " ", str(value or "")).strip()


def _safe_fragment(value: Any) -> str:
    text = _text(value)
    if not text:
        return ""
    sanitized, _ = sanitize_fragment(text)
    if not sanitized:
        return ""
    if not re.search(r"<(?:p|ul|ol)\b", sanitized, flags=re.I):
        sanitized = f"<p>{sanitized}</p>"
    return sanitized


def _research_text(value: Any) -> str:
    if isinstance(value, Mapping):
        value = value.get("text") or value.get("claim") or value.get("content") or value.get("summary")
    return _text(value)


def _render_claim_list(values: Any, *, class_name: str) -> str:
    if not isinstance(values, list):
        return ""
    items: list[str] = []
    for value in values:
        text = _research_text(value)
        if not text:
            continue
        safe = _safe_fragment(text)
        if safe:
            items.append(f"<li>{safe}</li>")
    if not items:
        return ""
    return f'<ul class="{escape(class_name, quote=True)}">{"".join(items)}</ul>'


def _render_availability_summary(availability: Mapping[str, Any] | None) -> str:
    availability = availability or {}
    if not availability:
        return ""
    values: list[str] = []
    if availability.get("available_with_prices_developments") is not None:
        values.append(
            f'{int(availability["available_with_prices_developments"]):,} developments with current pricing'
        )
    if availability.get("limited_developments") is not None:
        values.append(f'{int(availability["limited_developments"]):,} with a limited-availability signal')
    if availability.get("sold_out_developments") is not None:
        values.append(f'{int(availability["sold_out_developments"]):,} explicitly sold out')
    if availability.get("no_current_price_developments") is not None:
        values.append(
            f'{int(availability["no_current_price_developments"]):,} without a current price or parsed price list'
        )
    if not values:
        return ""
    note = _text(availability.get("availability_note")) or (
        "No current price or parsed price list can indicate unavailable or sold-out inventory, "
        "but it is not a confirmed sold-out status."
    )
    total = availability.get("total_developments")
    total_text = ""
    try:
        total_text = f'{int(total):,} developments tracked · ' if total is not None else ""
    except (TypeError, ValueError):
        total_text = ""
    exclusive = availability.get("availability_categories_exclusive") is True
    disclosure = (
        "These are development-level signals and may overlap; no percentage composition is shown."
        if not exclusive
        else "The source marks these categories as mutually exclusive."
    )
    return (
        '<section class="ci-availability-summary" data-ci-section="availability">'
        "<header><h2>Availability signals</h2></header>"
        f'<p class="ci-availability-metrics">{escape(total_text + " · ".join(values))}</p>'
        f'<p class="ci-availability-note">{escape(note)}</p>'
        f'<p class="ci-availability-disclosure">{escape(disclosure)}</p>'
        "</section>"
    )


def _render_availability_from_presentation(presentation: Mapping[str, Any]) -> dict[str, Any]:
    """Adapt the bounded presentation model to the legacy renderer shape."""
    model = presentation.get("availability")
    if not isinstance(model, Mapping):
        return {}
    result: dict[str, Any] = {
        "total_developments": model.get("total_developments"),
        "availability_categories_exclusive": model.get("partition_verified") is True,
        "availability_note": model.get("note"),
    }
    for signal in model.get("signals") or []:
        if not isinstance(signal, Mapping):
            continue
        key = _text(signal.get("key"))
        if key and signal.get("value") is not None:
            result[key] = signal.get("value")
    return result


def _render_history_from_presentation(presentation: Mapping[str, Any]) -> list[Mapping[str, Any]]:
    """Return only the bounded city history selected for page presentation."""
    history = presentation.get("history")
    if not isinstance(history, Mapping):
        return []
    rows = history.get("display")
    return [row for row in rows if isinstance(row, Mapping)] if isinstance(rows, list) else []


def _render_price_history(history: Iterable[Mapping[str, Any]]) -> str:
    rows = [row for row in history if isinstance(row, Mapping)]
    city_rows = [row for row in rows if _text(row.get("scope_type")).lower() == "city"]
    rows = city_rows or rows
    rows = sorted(rows, key=lambda row: _text(row.get("as_of") or row.get("week")))
    if not rows:
        return ""
    currencies = sorted({_text(row.get("currency")).upper() for row in rows if _text(row.get("currency"))})
    first_date = _text(rows[0].get("as_of"))[:10]
    last_date = _text(rows[-1].get("as_of"))[:10]
    coverage = f"{first_date}–{last_date}" if first_date and last_date else f"{len(rows):,} dated captures"
    items: list[str] = []
    for row in rows[-8:]:
        price = row.get("price_sqm")
        try:
            price_text = f"{float(price):,.0f}"
        except (TypeError, ValueError):
            continue
        currency = _text(row.get("currency"))
        label = f'{price_text}{(" " + currency) if currency else ""}/m²'
        details = [label]
        if row.get("observation_count") is not None:
            details.append(f'{int(row["observation_count"]):,} observations')
        if row.get("development_count") is not None:
            details.append(f'{int(row["development_count"]):,} developments')
        as_of = _text(row.get("as_of"))
        date_markup = (
            f' <time datetime="{escape(as_of, quote=True)}">{escape(as_of[:10])}</time>'
            if as_of
            else ""
        )
        items.append(f'<li><strong>{escape(_text(row.get("week")))}</strong> — {escape(" · ".join(details))}{date_markup}</li>')
    if not items:
        return ""
    currency_note = (
        " Reported currencies are shown as published; no cross-currency trend is calculated."
        if len(currencies) > 1
        else ""
    )
    return (
        '<section class="ci-price-history" data-ci-section="price-history">'
        "<header><h2>Available price history</h2></header>"
        f'<p data-history-coverage="{escape(coverage, quote=True)}">{len(rows):,} dated city captures · {escape(coverage)}. '
        f'Changing catalog observations are not a repeat-sales index or a forecast.{escape(currency_note)}</p>'
        f'<ul>{"".join(items)}</ul>'
        "</section>"
    )


def _money(value: Any) -> str | None:
    if value is None:
        return None
    try:
        number = float(value)
    except (TypeError, ValueError):
        return None
    if number <= 0:
        return None
    return f"${number:,.0f}"


def _price_label(item: Mapping[str, Any]) -> str:
    if item.get("pricing_on_request"):
        return "Pricing on request"
    minimum = _money(item.get("price_usd_min"))
    maximum = _money(item.get("price_usd_max"))
    if minimum and maximum and minimum != maximum:
        return f"{minimum}–{maximum}"
    return minimum or maximum or "Pricing not currently reported"


def _pps_label(item: Mapping[str, Any]) -> str | None:
    value = item.get("price_per_sqm")
    if value in (None, ""):
        return None
    try:
        number = float(value)
    except (TypeError, ValueError):
        return None
    currency = _text(item.get("price_sqm_currency"))
    suffix = f" {currency}" if currency else ""
    return f"{number:,.0f}{suffix}/m²"


def _image(item: Mapping[str, Any], *, featured: bool = False) -> str:
    url = _text(item.get("image_url"))
    alt = _text(item.get("image_alt")) or f"{_text(item.get('development_name')) or 'Property'} in Playa del Carmen"
    attrs = [f'src="{escape(url, quote=True)}"', f'alt="{escape(alt, quote=True)}"']
    for key in ("image_width", "image_height"):
        if item.get(key):
            attrs.append(f'{key.removeprefix("image_")}="{int(item[key])}"')
    attrs.append('loading="eager"' if featured else 'loading="lazy"')
    return f'<img {" ".join(attrs)}>'


def _link(url: Any, label: Any, *, class_name: str | None = None) -> str:
    href = _text(url)
    text = _text(label)
    class_attr = f' class="{escape(class_name, quote=True)}"' if class_name else ""
    return f'<a href="{escape(href, quote=True)}"{class_attr}>{escape(text)}</a>'


def render_neighborhood_brochure(
    neighborhoods: Iterable[Mapping[str, Any]],
    *,
    research: Mapping[str, Any] | None = None,
    availability: Mapping[str, Any] | None = None,
    price_history: Iterable[Mapping[str, Any]] = (),
    presentation: Mapping[str, Any] | None = None,
) -> str:
    rows = [row for row in neighborhoods if isinstance(row, Mapping) and _text(row.get("name"))]
    if isinstance(presentation, Mapping):
        rendered_availability = _render_availability_from_presentation(presentation)
        history_rows = _render_history_from_presentation(presentation)
    else:
        rendered_availability = availability or {}
        history_rows = list(price_history)
    research = research or {}
    research_keys = (
        "market_thesis",
        "investment_position",
        "deep_market_context",
        "regulatory_outlook",
        "tailwinds",
        "headwinds",
    )
    if not rows and not any(research.get(key) for key in research_keys) and not rendered_availability and not history_rows:
        return ""
    claims = research.get("neighborhood_claims") or {}
    parts = ['<section class="ci-brochure-neighborhoods" data-ci-section="neighborhoods">']
    parts.append("<header><h2>Market intelligence and neighborhood signals</h2></header>")
    market_state = _research_text(research.get("market_state"))
    thesis = _safe_fragment(research.get("market_thesis"))
    if market_state or thesis:
        parts.append('<article class="ci-market-overview" data-ci-section="market-overview">')
        if market_state:
            parts.append(f'<p class="ci-market-state"><strong>{escape(market_state)}</strong></p>')
        if thesis:
            parts.append(thesis)
        parts.append("</article>")
    research_sections = (
        ("Investment position", "investment_position", "ci-investment-position"),
        ("Deep market context", "deep_market_context", "ci-deep-market-context"),
        ("Regulatory outlook", "regulatory_outlook", "ci-regulatory-outlook"),
    )
    for title, key, class_name in research_sections:
        fragment = _safe_fragment(research.get(key))
        if fragment:
            parts.append(
                f'<article class="{class_name}" data-ci-section="{escape(key, quote=True)}">'
                f"<h3>{escape(title)}</h3>{fragment}</article>"
            )
    for title, key, class_name in (
        ("Tailwinds", "tailwinds", "ci-tailwinds"),
        ("Headwinds", "headwinds", "ci-headwinds"),
    ):
        claim_list = _render_claim_list(research.get(key), class_name=class_name)
        if claim_list:
            parts.append(
                f'<article class="{class_name}" data-ci-section="{class_name}"><h3>{escape(title)}</h3>{claim_list}</article>'
            )
    availability_markup = _render_availability_summary(rendered_availability)
    if availability_markup:
        parts.append(availability_markup)
    history_markup = _render_price_history(history_rows)
    if history_markup:
        parts.append(history_markup)
    if rows:
        parts.append('<section class="ci-neighborhood-list" data-ci-section="neighborhood-list">')
    for row in rows[:12]:
        name = _text(row.get("name"))
        signal = _text(row.get("signal"))
        interpretation = row.get("interpretation_html") or claims.get(name)
        if isinstance(interpretation, Mapping):
            interpretation = interpretation.get("text")
        parts.append(
            f'<article class="ci-neighborhood-dossier" data-neighborhood="{escape(name, quote=True)}">'
            f'<header><h3>{escape(name)}</h3>'
            + (f'<span class="ci-signal">{escape(signal)}</span>' if signal else "")
            + "</header>"
        )
        metrics: list[str] = []
        if row.get("median_price_sqm") is not None:
            currency = _text(row.get("price_sqm_currency"))
            metrics.append(f'{float(row["median_price_sqm"]):,.0f}{(" " + currency) if currency else ""}/m²')
        if row.get("available_with_prices_developments") is not None:
            metrics.append(f'{int(row["available_with_prices_developments"]):,} with current pricing')
        if row.get("no_current_price_developments") is not None:
            metrics.append(f'{int(row["no_current_price_developments"]):,} without current pricing')
        if row.get("limited_developments") is not None:
            metrics.append(f'{int(row["limited_developments"]):,} limited signal')
        if metrics:
            parts.append(f'<p class="ci-neighborhood-metrics">{escape(" · ".join(metrics))}</p>')
        safe_interpretation = _safe_fragment(interpretation)
        if safe_interpretation:
            parts.append(safe_interpretation)
        parts.append("</article>")
    if rows:
        parts.append("</section>")
    parts.append("</section>")
    return "".join(parts)


def _listing_article(item: Mapping[str, Any], *, featured: bool = False) -> str:
    listing_id = _text(item.get("property_listing_id"))
    name = _text(item.get("development_name")) or "Property listing"
    neighborhood = _text(item.get("neighborhood"))
    change = _text(item.get("change_label"))
    category = _text(item.get("opportunity_category"))
    price = _price_label(item)
    pps = _pps_label(item)
    reason = _safe_fragment(item.get("why_it_qualifies"))
    classes = "ci-shortlist-featured" if featured else "ci-shortlist-dossier"
    attrs = [f'class="{classes}"', f'data-listing-id="{escape(listing_id, quote=True)}"']
    if change:
        attrs.append(f'data-change="{escape(change, quote=True)}"')
    if category:
        attrs.append(f'data-category="{escape(category, quote=True)}"')
    parts = [f'<article {" ".join(attrs)}>']
    parts.append(f'<figure class="ci-shortlist-image">{_image(item, featured=featured)}')
    parts.append(f'<figcaption>{escape(name)}{(" · " + escape(neighborhood)) if neighborhood else ""}</figcaption></figure>')
    parts.append("<header>")
    parts.append(f"<h3>{escape(name)}</h3>" if featured else f"<h4>{escape(name)}</h4>")
    if change:
        parts.append(f'<span class="ci-change-label">{escape(change)}</span>')
    if category:
        parts.append(f'<span class="ci-opportunity-label">{escape(category)}</span>')
    parts.append("</header>")
    if neighborhood:
        parts.append(f'<p class="ci-shortlist-neighborhood">{escape(neighborhood)}</p>')
    parts.append(f'<p class="ci-shortlist-price"><strong>{escape(price)}</strong>')
    if pps:
        parts.append(f' <span>{escape(pps)}</span>')
    parts.append("</p>")
    if reason:
        parts.append(f'<div class="ci-shortlist-rationale">{reason}</div>')
    parts.append(_link(item.get("public_url"), "View property", class_name="ci-shortlist-link"))
    parts.append("</article>")
    return "".join(parts)


def render_investor_shortlist(
    shortlist: Iterable[Mapping[str, Any]],
    *,
    city_name: str,
    view_all_url: str,
) -> str:
    rows = [row for row in shortlist if isinstance(row, Mapping)]
    if not rows:
        return ""
    featured = rows[0]
    parts = ['<section class="ci-brochure-shortlist" data-ci-section="investor-shortlist">']
    parts.append(f'<header><h2>Investor shortlist</h2><p>{escape(city_name)} opportunities selected from current inventory.</p></header>')
    parts.append(_listing_article(featured, featured=True))
    supporting = rows[1:]
    if supporting:
        parts.append('<div class="ci-shortlist-supporting">')
        for row in supporting:
            parts.append(_listing_article(row))
        parts.append("</div>")
    parts.append(_link(view_all_url, f"View all {city_name} properties", class_name="ci-view-all-properties"))
    parts.append("</section>")
    return "".join(parts)


def render_evidence_ledger(
    evidence: Iterable[Mapping[str, Any]],
    *,
    research: Mapping[str, Any] | None = None,
    news: Iterable[Mapping[str, Any]] | None = None,
    reference_at: Any = None,
) -> str:
    # ``evidence`` is intentionally not rendered as a public ledger.  It may
    # contain internal catalog records, stale research, or undated grounding
    # chunks.  Those remain in the package/audit export; the page only receives
    # the bounded public article surface plus confidence and known gaps.
    del evidence
    research = research or {}
    window = min(
        MAX_RECENT_ARTICLE_DAYS,
        max(1, int(research.get("news_window_days") or MAX_RECENT_ARTICLE_DAYS)),
    )
    reference = reference_at or research.get("generated_at") or datetime.now(timezone.utc)
    article_values = list(news) if news is not None else research.get("news") or []
    presentation = build_presentation_model(
        {
            "city": {"name": "City"},
            "news": article_values,
            "research": research,
            "generated_at": reference,
            "news_window_days": window,
        }
    )
    recent_news = presentation["recent_public_news"]
    if not research and not recent_news:
        return ""
    parts = ['<section class="ci-brochure-evidence" data-ci-section="evidence-ledger">']
    parts.append("<header><h2>Evidence, confidence, and limitations</h2></header>")
    parts.append('<section class="ci-recent-news" data-ci-section="recent-news"><h3>Recent city news</h3>')
    if recent_news:
        parts.append('<ul class="ci-recent-news-list">')
        for item in recent_news:
            title_link = _link(item["public_url"], item["title"], class_name="ci-no-translate")
            note = f'<p class="ci-recent-news-note">{escape(item["relevance_note"])}</p>' if item.get("relevance_note") else ""
            parts.append(
                f'<li>{title_link} <small class="ci-no-translate">{escape(item["publisher"])}</small> '
                f'<time datetime="{escape(item["published_at"], quote=True)}">{escape(item["published_at"][:10])}</time>{note}</li>'
            )
        parts.append("</ul>")
    else:
        parts.append(
            f'<p class="ci-recent-news-empty">No qualifying local articles were published in the last {window} days.</p>'
        )
    parts.append("</section>")
    confidence = _text(research.get("confidence"))
    source_count = research.get("source_count")
    grounding_count = research.get("grounding_source_count")
    confidence_bits = []
    if confidence:
        confidence_bits.append(f"Confidence: {confidence}")
    if source_count is not None:
        confidence_bits.append(f"{int(source_count):,} research sources")
    if grounding_count is not None:
        confidence_bits.append(f"{int(grounding_count):,} grounded sources")
    if confidence_bits:
        parts.append(f'<p class="ci-research-confidence">{escape(" · ".join(confidence_bits))}</p>')
    gaps = research.get("gaps")
    gap_list = _render_claim_list(gaps, class_name="ci-known-gaps")
    if gap_list:
        parts.append(f'<h3>Known gaps</h3>{gap_list}')
    parts.append(
        '<p class="ci-evidence-boundary">Public article links are limited to dated, direct publisher URLs in the current window. '
        'Internal catalog observations and full source records remain available in the audit export.</p>'
    )
    parts.append("</section>")
    return "".join(parts)


class _ContractParser(HTMLParser):
    def __init__(self) -> None:
        super().__init__(convert_charrefs=True)
        self.issues: list[dict[str, Any]] = []
        self.stack: list[str] = []
        self.anchor_text: list[str] | None = None
        self.image_count = 0

    def handle_starttag(self, tag: str, attrs: list[tuple[str, str | None]]) -> None:
        tag = tag.lower()
        if tag not in ALLOWED_TAGS:
            self.issues.append({"code": "tag_not_allowed", "tag": tag, "message": f"tag {tag} is not allowed"})
            return
        attr_names = {name.lower() for name, _ in attrs}
        for name, value in attrs:
            name = name.lower()
            if name not in ALLOWED_ATTRIBUTES and not name.startswith("data-"):
                self.issues.append({"code": "attribute_not_allowed", "attribute": name, "message": f"attribute {name} is not allowed"})
            if name == "id" or name == "style" or name.startswith("on"):
                self.issues.append({"code": "unsafe_attribute", "attribute": name, "message": f"attribute {name} is not allowed"})
            if name in {"href", "src"} and value:
                parsed = urlparse(value)
                if parsed.scheme.lower() != "https" or not parsed.netloc:
                    self.issues.append({"code": "unsafe_url", "attribute": name, "message": f"{name} must be an https URL"})
        if tag == "img":
            self.image_count += 1
            if not dict(attrs).get("alt", "").strip():
                self.issues.append({"code": "image_alt_missing", "message": "images require alt text"})
            if not dict(attrs).get("src", "").strip():
                self.issues.append({"code": "image_src_missing", "message": "images require a source URL"})
        if tag == "a":
            if not dict(attrs).get("href", "").strip():
                self.issues.append({"code": "link_href_missing", "message": "links require an href"})
            self.anchor_text = []
        self.stack.append(tag)

    def handle_startendtag(self, tag: str, attrs: list[tuple[str, str | None]]) -> None:
        self.handle_starttag(tag, attrs)
        self.handle_endtag(tag)

    def handle_endtag(self, tag: str) -> None:
        tag = tag.lower()
        if tag == "a" and self.anchor_text is not None and not _text("".join(self.anchor_text)):
            self.issues.append({"code": "link_name_missing", "message": "links require an accessible name"})
            self.anchor_text = None
        if tag in self.stack:
            self.stack.pop()

    def handle_data(self, data: str) -> None:
        if self.anchor_text is not None:
            self.anchor_text.append(data)


def validate_html_contract(
    html_fragments: Mapping[str, str],
    *,
    require_casamigo_links: bool = True,
) -> list[dict[str, Any]]:
    issues: list[dict[str, Any]] = []
    for name in BROCHURE_FRAGMENT_KEYS:
        value = html_fragments.get(name)
        if value is None:
            issues.append({"code": "fragment_missing", "field": name, "message": f"{name} is missing"})
            continue
        parser = _ContractParser()
        parser.feed(value)
        parser.close()
        issues.extend({**issue, "field": name} for issue in parser.issues)
        if re.search(r"<(?:script|style|iframe|form|svg)\b|\son[a-z-]+\s*=", value, flags=re.I):
            issues.append({"code": "executable_markup", "field": name, "message": "brochure HTML contains executable markup"})
        if require_casamigo_links:
            # Images may be hosted by Webflow or another approved CDN.  Only
            # navigation links are constrained to the Casamigo host.
            for attribute, url in re.findall(r'(href|src)="([^"]+)"', value, flags=re.I):
                if attribute.lower() != "href":
                    continue
                parsed = urlparse(url)
                if parsed.netloc and parsed.netloc.lower().removeprefix("www.") != "casamigo.net" and "/evidence" not in name:
                    # Research evidence may point to external sources; listing
                    # and brochure navigation must remain on the Casamigo site.
                    if name == "investor_shortlist_html":
                        issues.append({"code": "listing_url_host", "field": name, "message": "shortlist links must resolve to casamigo.net"})
    return issues


def render_brochure_fragments(
    package: Mapping[str, Any],
    *,
    city_name: str,
    view_all_url: str,
) -> dict[str, str]:
    """Render all generated Rich Text fields from a validated package."""
    presentation = package.get("presentation")
    if not isinstance(presentation, Mapping):
        presentation = build_presentation_model(package)
    fragments = {
        "neighborhood_brochure_html": render_neighborhood_brochure(
            package.get("neighborhoods") or [],
            research=package.get("research") or {},
            availability=package.get("availability") or {},
            price_history=package.get("price_sqm_history") or [],
            presentation=presentation,
        ),
        "investor_shortlist_html": render_investor_shortlist(
            package.get("shortlist") or [],
            city_name=city_name,
            view_all_url=view_all_url,
        ),
        "evidence_ledger_html": render_evidence_ledger(
            package.get("evidence") or [],
            research=package.get("research") or {},
            news=package.get("news") or (package.get("research") or {}).get("news") or [],
            reference_at=package.get("generated_at") or package.get("as_of"),
        ),
    }
    return fragments
