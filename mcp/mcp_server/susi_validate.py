"""Is a Susi row correct, and does the live site show it? (go-live gate)

The drip writes a row hidden (`published: false`), reads it back, and shows it
only when this module finds nothing wrong with it; after publishing it checks
the live English and Spanish pages. Every check compares the stored row with
the record it was written from, never with itself:

- the price is the record's current price (`catalog.with_current_price`,
  projected by `wix_service.build_fields`), converted into the row's pinned
  currency: an amount where the record has one, "on request" where it has none
  (plan §3, D1), and the freshness notice when the record's source is old;
- the row is in the record's city;
- every English text field has a Spanish twin, and no listing prose states a
  price, a currency, a year, availability, delivery or a yield;
- the hero and gallery are media objects served from Wix Media.

A finding is a string naming the field and what is wrong with it. An empty list
means the row may be shown.
"""
from __future__ import annotations

import html
import re
import time
import unicodedata

from . import catalog, currency, site_text

SITE_BASE_URL = "https://www.susimacdonald.com"
USER_AGENT = "srv-content-platform/1.0 (listing check)"
# The row's amount is converted when it is written and frozen while its source
# range is unchanged (`wix_service._price_source_range`), so today's rate may
# differ a little from the one it was written with.
PRICE_TOLERANCE = 0.05

_TEXT_PAIRS = (
    ("title", "titleEs"),
    ("summary", "summaryEs"),
    ("description", "descriptionEs"),
    ("metaDescription", "metaDescriptionEs"),
)
_PROSE_FIELDS = ("summary", "summaryEs", "description", "descriptionEs",
                 "metaDescription", "metaDescriptionEs")
# What listing prose never states (owner rule): availability, sale state,
# delivery and returns. Marketing adjectives are the writer's concern, not a
# reason to hide a correct row.
_CLAIM = re.compile(
    r"\b(?:sold|vendid[oa]s?|available|availability|disponible\w*|"
    r"delivery|handover|entrega\w*|yield\w*|rendimiento\w*|roi|"
    r"plusval[ií]a|appreciation|rentabilidad)\b",
    re.IGNORECASE,
)
_YEAR = re.compile(r"\b(?:19|20)\d{2}\b")
_TAG = re.compile(r"<[^>]+>")


def plain(value) -> str:
    """Visible text of a field: rich text without tags, entities decoded."""
    if value is None:
        return ""
    if not isinstance(value, str):
        value = str(value)
    return " ".join(html.unescape(_TAG.sub(" ", value)).split())


def _amount(value) -> float | None:
    if isinstance(value, bool) or value in (None, ""):
        return None
    try:
        number = float(value)
    except (TypeError, ValueError):
        return None
    return number if number > 0 else None


def expected_fields(dev: dict) -> dict:
    """The fields the record says the row should carry today."""
    from . import wix_service

    payload = catalog.with_current_price(dev, catalog.build_payload(dev))
    return wix_service.build_listings_fields(dev, payload)


def _media_findings(remote: dict) -> list[str]:
    findings = []
    hero = remote.get("heroImage")
    if not isinstance(hero, dict) or not str(hero.get("url") or "").startswith("https://"):
        findings.append("heroImage: not a media object with an https url")
    gallery = remote.get("gallery")
    if not isinstance(gallery, list) or not gallery:
        findings.append("gallery: empty")
    else:
        bare = [index for index, entry in enumerate(gallery)
                if not isinstance(entry, dict) or not str(entry.get("url") or "")]
        if bare:
            findings.append(f"gallery: {len(bare)} entries are not media objects")
    return findings


def prose_findings(remote: dict) -> list[str]:
    """What the row's existing prose states that listing prose never may.

    The drip replaces prose with findings by the checked per-site text (owner,
    2026-12-23); an empty field is filled either way.
    """
    findings = []
    for english, spanish in _TEXT_PAIRS[1:]:
        en, es = plain(remote.get(english)), plain(remote.get(spanish))
        if en and es and en == es:
            findings.append(f"{spanish}: same as the English text")
    names = [plain(remote.get(key)) for key in ("title", "titleEs") if plain(remote.get(key))]
    for field in _PROSE_FIELDS:
        text = plain(remote.get(field))
        if not text:
            continue
        marker = site_text._MARKER.search(text)
        if marker:
            findings.append(f"{field}: states a price or currency ({marker.group()!r})")
        # A year in the listing's own name ("Spirit 1978") is not a date claim.
        unnamed = text
        for listing_name in names:
            unnamed = unnamed.replace(listing_name, " ")
        year = _YEAR.search(unnamed)
        if year:
            findings.append(f"{field}: states a year ({year.group()!r})")
        claims = sorted({match.group().lower() for match in _CLAIM.finditer(text)})
        if claims:
            findings.append(f"{field}: states {', '.join(repr(c) for c in claims)}")
    return findings


def _text_findings(remote: dict) -> list[str]:
    findings = []
    for english, spanish in _TEXT_PAIRS:
        if not plain(remote.get(english)):
            findings.append(f"{english}: empty")
        if not plain(remote.get(spanish)):
            findings.append(f"{spanish}: empty")
    return findings + prose_findings(remote)


def _price_findings(remote: dict, expected: dict) -> list[str]:
    findings = []
    want_request = bool(expected.get("priceOnRequest"))
    have_request = bool(remote.get("priceOnRequest"))
    if want_request != have_request:
        findings.append(
            "priceOnRequest: row says "
            f"{have_request}, record says {want_request}")
        return findings
    if want_request:
        for key in ("priceFrom", "priceTo"):
            if _amount(remote.get(key)) is not None:
                findings.append(f"{key}: row states an amount the record does not have")
        return findings
    row_currency = str(remote.get("currency") or "USD").upper()
    want_currency = str(expected.get("currency") or "USD").upper()
    for key in ("priceFrom", "priceTo"):
        want = _amount(expected.get(key))
        have = _amount(remote.get(key))
        if want is None and have is None:
            continue
        if want is None or have is None:
            findings.append(f"{key}: row {have!r}, record {want!r}")
            continue
        converted = currency.convert(want, want_currency, row_currency)
        if converted is None:
            findings.append(f"{key}: cannot convert {want_currency} to {row_currency}")
            continue
        if abs(have - converted) > PRICE_TOLERANCE * converted:
            findings.append(
                f"{key}: row {have:,.0f} {row_currency}, record "
                f"{converted:,.0f} {row_currency}")
    want_shape = str(expected.get("priceShape") or "")
    if want_shape and str(remote.get("priceShape") or "") != want_shape:
        findings.append(
            f"priceShape: row {remote.get('priceShape')!r}, record {want_shape!r}")
    return findings


def check_row(dev: dict, remote: dict, *, expected: dict | None = None) -> list[str]:
    """Everything wrong with a stored row, compared with its record."""
    if not isinstance(remote, dict) or not remote:
        return ["row: empty readback"]
    expected = expected if isinstance(expected, dict) else expected_fields(dev)
    findings = []
    slug = str(remote.get("slug") or "")
    if not slug:
        findings.append("slug: empty")
    city = str(remote.get("city") or "")
    want_city = str(expected.get("city") or "")
    if not city:
        findings.append("city: empty")
    elif want_city and city != want_city:
        findings.append(f"city: row {city!r}, record {want_city!r}")
    findings += _price_findings(remote, expected)
    want_notice = bool(plain(expected.get("notice")))
    if want_notice != bool(plain(remote.get("notice"))):
        findings.append(
            "notice: " + ("missing; the record's price source is old"
                          if want_notice else "row states a notice the record does not"))
    if want_notice and not plain(remote.get("noticeEs")):
        findings.append("noticeEs: empty")
    findings += _text_findings(remote)
    findings += _media_findings(remote)
    if not str(remote.get("confidence") or ""):
        findings.append("confidence: empty")
    return findings


def _media_key(remote: dict) -> str:
    """The Wix Media file id of the hero, which the page's image urls carry."""
    hero = remote.get("heroImage")
    url = str(hero.get("url") or "") if isinstance(hero, dict) else ""
    name = url.rstrip("/").rsplit("/", 1)[-1]
    return name.split(".", 1)[0] if name else ""


def check_live(remote: dict, *, base_url: str = SITE_BASE_URL, get=None) -> list[str]:
    """What the live English and Spanish pages fail to show of the row."""
    if get is None:
        import requests
        get = requests.get
    slug = str(remote.get("slug") or "")
    if not slug:
        return ["slug: empty"]
    findings = []
    price = _amount(remote.get("priceFrom"))
    media = _media_key(remote)
    for prefix, title_key in (("", "title"), ("/es", "titleEs")):
        path = f"{prefix}/real-estate-listings/{slug}"
        try:
            response = get(
                base_url + path,
                # A query string the edge has not cached, so the answer is the
                # page as it renders now.
                params={"check": str(int(time.time()))},
                headers={"User-Agent": USER_AGENT},
                allow_redirects=False,
                timeout=60,
            )
        except Exception as exc:  # noqa: BLE001 - a failed fetch is a finding
            findings.append(f"{path}: fetch failed ({exc.__class__.__name__})")
            continue
        if response.status_code != 200:
            findings.append(f"{path}: HTTP {response.status_code}")
            continue
        # The page names no charset, so `requests` would decode it as Latin-1
        # and no accented title ("TAO Náutico") would ever match.
        raw = getattr(response, "content", None)
        text = (raw.decode("utf-8", "replace") if isinstance(raw, bytes)
                else response.text or "")
        body = unicodedata.normalize("NFC", html.unescape(text))
        title = unicodedata.normalize(
            "NFC", plain(remote.get(title_key) or remote.get("title")))
        if title and title not in body:
            findings.append(f"{path}: title {title!r} not on the page")
        if price is not None and f"{int(round(price)):,}" not in body:
            findings.append(f"{path}: price {price:,.0f} not on the page")
        if media and media not in body:
            findings.append(f"{path}: hero image not on the page")
    return findings


__all__ = ["SITE_BASE_URL", "check_live", "check_row", "expected_fields", "plain",
           "prose_findings"]
