"""Is a Susi row correct, and does the live site show it? (go-live gate)

The drip writes a row hidden (`published: false`), reads it back, and shows it
only when this module finds nothing wrong with it; after publishing it checks
the live English and Spanish pages. The row is written whole from the record
(`wix_service.row_body`), so the check is one comparison: every field the
record owns must hold the record's value today, and a field the record does not
state must be empty (owner, 2026-12-23). On top of that:

- every English text field has a Spanish twin, and no listing prose states a
  price, a currency, a year, availability, delivery or a yield; a withdrawn row
  (`wix_service.is_withdrawn`) keeps only the old prose that passes that rule;
- the hero and gallery are media objects served from Wix Media when the record
  has photos, and absent when it has none.

A finding is a string naming the field and what is wrong with it. An empty list
means the row may be shown.
"""
from __future__ import annotations

import html
from html.parser import HTMLParser
import re
import time
import unicodedata

from . import catalog, currency, site_text

SITE_BASE_URL = "https://www.susimacdonald.com"
USER_AGENT = "srv-content-platform/1.0 (listing check)"
# A row's amount is converted at the rate of the day it was written; within this
# it is the same price, beyond it the row is rewritten.
PRICE_TOLERANCE = 0.01
# Compared by presence only: derived from the amounts, worded at the day's rate.
_PRESENCE_ONLY = frozenset({"priceNote", "priceHistory"})
_MEDIA_FIELDS = frozenset({"heroImage", "gallery"})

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


class _LiveProseParser(HTMLParser):
    """Collect prose units from the listing's visible lede and chapter bodies."""

    _BLOCKS = {"ld-story__lede", "ld-chapter__body"}
    _IGNORED = {"script", "style", "noscript", "template", "head", "title"}
    _LISTS = {"ul", "ol"}

    def __init__(self):
        super().__init__(convert_charrefs=True)
        self.stack = []
        self.block_depth = 0
        self.ignored_depth = 0
        self.list_depth = 0
        self.paragraph_depth = 0
        self.current = []
        self.units = []

    def handle_starttag(self, tag, attrs):
        attrs = dict(attrs)
        classes = set((attrs.get("class") or "").split())
        entering_block = bool(classes & self._BLOCKS)
        self.stack.append((tag, entering_block, tag in self._IGNORED, tag in self._LISTS))
        self.block_depth += int(entering_block)
        self.ignored_depth += int(tag in self._IGNORED)
        self.list_depth += int(tag in self._LISTS)
        if tag == "p" and self.block_depth and not self.ignored_depth and not self.list_depth:
            if self.paragraph_depth == 0:
                prefix = " ".join("".join(self.current).split())
                if prefix:
                    self.units.append(prefix)
                self.current = []
            self.paragraph_depth += 1

    def handle_startendtag(self, tag, attrs):
        self.handle_starttag(tag, attrs)
        self.handle_endtag(tag)

    def handle_data(self, data):
        if self.block_depth and not self.ignored_depth and not self.list_depth:
            self.current.append(data)

    def handle_endtag(self, tag):
        index = next((i for i in range(len(self.stack) - 1, -1, -1)
                      if self.stack[i][0] == tag), None)
        if index is None:
            return
        closing = self.stack[index:]
        del self.stack[index:]
        for closed_tag, entering_block, ignored, is_list in reversed(closing):
            if closed_tag == "p" and self.paragraph_depth:
                self.paragraph_depth -= 1
                if not self.paragraph_depth:
                    text = " ".join("".join(self.current).split())
                    if text:
                        self.units.append(text)
                    self.current = []
            self.block_depth -= int(entering_block)
            self.ignored_depth -= int(ignored)
            self.list_depth -= int(is_list)
        if not self.block_depth and self.current:
            text = " ".join("".join(self.current).split())
            if text:
                self.units.append(text)
            self.current = []


def _live_prose(page: str) -> list[str]:
    parser = _LiveProseParser()
    parser.feed(page)
    parser.close()
    return parser.units


def _repeated_live_prose(units: list[str]) -> list[str]:
    seen, repeated = set(), set()
    for unit in units:
        # Paragraphs are one unit; plain prose can contain multiple sentences.
        pieces = re.split(r"(?<=[.!?])\s+", unit)
        for piece in pieces:
            key = unicodedata.normalize("NFC", piece).casefold()
            key = " ".join(re.findall(r"\w+", key, flags=re.UNICODE))
            if len(key.split()) < 4:
                continue
            if key in seen:
                repeated.add(" ".join(piece.split()))
            seen.add(key)
    return sorted(repeated)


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
    """The fields the record says the row should carry today.

    Prose and photos are not projected here (they come from the checked text
    and the media import); `_photos` is how many photos the record has.
    """
    from . import wix_service

    payload = catalog.with_current_price(dev, catalog.build_payload(dev))
    fields = wix_service.build_listings_fields(dev, payload)
    withdrawn = wix_service.is_withdrawn(str(dev.get("slug") or ""))
    if withdrawn:
        fields = wix_service.withdrawn_row(fields)
    fields["_photos"] = len(payload.get("gallery") or [])
    fields["_withdrawn"] = withdrawn
    return fields


def _same(key: str, have, want) -> bool:
    if isinstance(want, bool) or isinstance(have, bool):
        return bool(have) == bool(want)
    if isinstance(want, (int, float)) and not isinstance(want, bool):
        try:
            return abs(float(have) - float(want)) <= 1e-4 * max(1.0, abs(float(want)))
        except (TypeError, ValueError):
            return False
    if isinstance(want, (list, tuple)) or isinstance(have, (list, tuple)):
        return sorted(map(str, want or [])) == sorted(map(str, have or []))
    return plain(have) == plain(want)


def _empty(value) -> bool:
    return value in (None, "", [], {}) or (isinstance(value, str) and not plain(value))


def record_findings(remote: dict, expected: dict) -> list[str]:
    """Every record-owned field whose row value is not the record's."""
    from . import wix_service

    skip = (set(wix_service.SITE_OWNED_FIELDS) | set(_PROSE_FIELDS) | _MEDIA_FIELDS
            | {"titleEs", "priceFrom", "priceTo", "priceOnRequest", "priceShape"})
    findings = []
    keys = {key for key in set(expected) | set(remote)
            if not key.startswith("_") and not key.startswith("link-") and key not in skip}
    for key in sorted(keys):
        want, have = expected.get(key), remote.get(key)
        if _empty(want) and _empty(have):
            continue
        if _empty(want):
            findings.append(f"{key}: row states {_short(have)}, the record states nothing")
        elif _empty(have):
            findings.append(f"{key}: empty, the record states {_short(want)}")
        elif key in _PRESENCE_ONLY:
            continue
        elif not _same(key, have, want):
            findings.append(f"{key}: row {_short(have)}, record {_short(want)}")
    return findings


def _short(value) -> str:
    text = repr(value) if not isinstance(value, str) else repr(plain(value))
    return text if len(text) <= 60 else text[:57] + "..."


def _media_findings(remote: dict, photos: int | None = None) -> list[str]:
    findings = []
    if photos == 0:
        if not _empty(remote.get("heroImage")) or not _empty(remote.get("gallery")):
            findings.append("gallery: row shows photos the record does not have")
        return findings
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
    for summary_key, description_key in (("summary", "description"),
                                          ("summaryEs", "descriptionEs")):
        summary = _prose_key(plain(remote.get(summary_key)))
        description = plain(remote.get(description_key))
        description_keyed = _prose_key(description)
        if summary and description_keyed.startswith(summary) and (
                len(description_keyed) == len(summary)
                or description_keyed[len(summary)] == " "):
            findings.append(
                f"{description_key}: starts with the same prose as {summary_key}")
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


def _prose_key(text: str) -> str:
    return " ".join(re.findall(r"\w+", unicodedata.normalize("NFC", text).casefold()))


def _text_findings(remote: dict) -> list[str]:
    findings = []
    for english, spanish in _TEXT_PAIRS:
        if english == "description" and not plain(remote.get(english)) and not plain(
                remote.get(spanish)):
            continue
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
    from . import wix_service

    expected = expected if isinstance(expected, dict) else expected_fields(dev)
    withdrawn = bool(expected.get("_withdrawn"))
    if withdrawn:
        # No approved publication and an expired source: the row keeps what it
        # already showed where the record is silent (`withdrawn_row`).
        expected = {**wix_service.withdrawn_row(expected, remote),
                    **{key: value for key, value in expected.items()
                       if key.startswith("_")}}
    findings = []
    if not str(remote.get("slug") or ""):
        findings.append("slug: empty")
    findings += record_findings(remote, expected)
    findings += _price_findings(remote, expected)
    if withdrawn:
        findings += prose_findings(remote)
        for field in ("title", "titleEs"):
            if not plain(remote.get(field)):
                findings.append(f"{field}: empty")
        if not _empty(remote.get("heroImage")) or not _empty(remote.get("gallery")):
            # Its photos are the live row's own, kept: they must be media objects.
            findings += _media_findings(remote, None)
    else:
        findings += _text_findings(remote)
        findings += _media_findings(remote, expected.get("_photos"))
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
        units = _live_prose(text)
        visible = unicodedata.normalize("NFC", " ".join(units))
        for field in ("summary", "description"):
            key = field + ("Es" if prefix else "")
            expected = unicodedata.normalize("NFC", plain(remote.get(key)))
            if expected and expected not in visible:
                findings.append(f"{path}: current {key} missing from visible story")
        duplicates = _repeated_live_prose(units)
        for repeated in duplicates:
            findings.append(f"{path}: repeated visible prose {repeated!r}")
    return findings


__all__ = ["SITE_BASE_URL", "check_live", "check_row", "expected_fields", "plain",
           "prose_findings", "record_findings"]
