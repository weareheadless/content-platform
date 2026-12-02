# -*- coding: utf-8 -*-
"""Publish catalog developments to the susimacdonald Headless Wix `Listings`.

This is the susimacdonald publication adapter, and it is the reference for the
others: one consumer, one projection of the catalog, no per-site pipeline.

Why it is a separate module from `wix_service`:

`wix_service` writes the **Editor** project's `Recipes` collection, whose fields
are the template's (`title1`, `introduction2`, `link-recipes-title`). The Editor
project is legacy: www.susimacdonald.com now renders the **Headless** project,
which has a purpose-built typed `Listings` collection (`priceFrom`, `bedsFrom`,
`heroImage`, `published`). Writing to `Recipes` publishes into a page nothing
renders.

So the two are different destinations with different shapes, not two settings of
one adapter. Keeping them apart means the legacy path can be deleted without
touching this one.

What this module does not do: it does not extract, classify or generate prose. It
reads what the catalog already holds (`catalog.build_payload`) and maps it onto
the Headless schema. A development with no facts is skipped, not invented.
"""
from __future__ import annotations

import json
import logging
import re
import urllib.error
import urllib.parse
import urllib.request
from typing import Any

from . import catalog, config, db, normalize

log = logging.getLogger("wix_headless")

WIX_API = "https://www.wixapis.com"
USER_AGENT = "Casamigo-Catalog/1.0"


class HeadlessSyncError(RuntimeError):
    """A safe, operator-displayable Headless publication error."""


def configured() -> bool:
    return bool(config.WIX_API_KEY and config.WIX_HEADLESS_SITE_ID)


def missing_configuration() -> list[str]:
    missing = []
    if not config.WIX_HEADLESS_ENABLED:
        missing.append("MCP_WIX_HEADLESS_ENABLED=true")
    if not config.WIX_API_KEY:
        missing.append("MCP_WIX_API_KEY or WIX_API_KEY")
    if not config.WIX_HEADLESS_SITE_ID:
        missing.append("MCP_WIX_HEADLESS_SITE_ID or WIX_CMS_SITE_ID")
    return missing


def _headers() -> dict[str, str]:
    return {
        "Authorization": config.WIX_API_KEY,
        "wix-site-id": config.WIX_HEADLESS_SITE_ID,
        "Content-Type": "application/json",
        "User-Agent": USER_AGENT,
    }


def _request(path: str, *, method: str = "GET", body: dict | None = None) -> dict:
    data = json.dumps(body).encode("utf-8") if body is not None else None
    request = urllib.request.Request(
        f"{WIX_API}{path}", data=data, method=method, headers=_headers(),
    )
    try:
        with urllib.request.urlopen(request, timeout=60) as response:
            raw = response.read().decode("utf-8")
            return json.loads(raw) if raw else {}
    except urllib.error.HTTPError as exc:
        detail = exc.read().decode("utf-8", "replace")[:400]
        raise HeadlessSyncError(
            f"Wix {method} {path} failed ({exc.code}): {detail}"
        ) from exc
    except urllib.error.URLError as exc:
        raise HeadlessSyncError(f"Wix {method} {path} unreachable: {exc.reason}") from exc


# ── identity ───────────────────────────────────────────────────────────────

def legacy_slug(name: str, location: str | None) -> str:
    """The URL shape susimacdonald already uses (`name---city`).

    The live site's routes are `/<name>---<city>`, so this must not invent a new
    canonical path: a changed slug creates a second item and orphans the first.
    """
    slug = f"{name} - {location}" if location else str(name or "")
    slug = slug.lower().replace(" - ", "---").replace(" ", "-")
    return re.sub(r"[^a-z0-9-]", "", slug)


# ── the mapping: catalog facts -> Headless `Listings` ──────────────────────

def _number(value: Any) -> float | None:
    if isinstance(value, bool):
        return None
    if isinstance(value, (int, float)):
        return float(value)
    return None


def _text(value: Any) -> str:
    return str(value or "").strip()


def _city_slug(value: Any) -> str:
    """The live collection stores cities as kebab slugs (`playa-del-carmen`)."""
    return re.sub(r"[^a-z0-9]+", "-", _text(value).casefold()).strip("-")


# A price list that states down-payment amounts instead of unit prices must not
# publish a price: the figure is a deposit, so a reader comparing it to a real
# price is comparing two different things. The catalog records this in the price
# note ("only 30% down-payment ... not full unit prices"), and it is the only
# signal that separates it from a listing whose deposits are merely mentioned
# beside real prices ("the $50,000 apartado / 30% enganche are deposits, not unit
# prices"). Hence: require an explicit "not full", or an explicit "no unit
# prices", and never trigger on a note that only mentions a deposit.
_DEPOSIT_WORDS = ("down payment", "down-payment", "enganche", "deposit")


def price_is_a_deposit(note: str) -> bool:
    text = str(note or "").casefold()
    if not text:
        return False
    if "no unit prices" in text:
        return True
    return "not full" in text and any(word in text for word in _DEPOSIT_WORDS)


def _is_rental(dev: dict, structured: dict) -> bool:
    from . import wix_content

    return wix_content.is_rental_listing(dev, structured)


# Fields the adapter is authoritative about: the catalog holds the fact, so it
# may overwrite whatever Wix currently has.
#
# Everything else in the collection (saleStatus, availability, featured,
# pricePeriod for a rental) is either a classification the catalog cannot derive
# reliably or an editorial decision, so it is preserved from the existing item.
# That is deliberate: overwriting `saleStatus` from `delivery_status` would flip
# hundreds of live listings on a guess.
AUTHORITATIVE_FIELDS = (
    "title", "slug", "city", "neighbourhood", "propertyTypes",
    "currency", "priceFrom", "priceTo", "priceOnRequest",
    "bedsFrom", "bedsTo", "baths", "builtArea",
    "latitude", "longitude",
)

# `summary` and `metaDescription` are **generated prose**, not extracted facts:
# the live collection holds copy a writer produced, while the catalog holds the
# developer's raw description. Writing the raw text over it would replace a
# written summary with a brochure sentence. They are therefore set only for a new
# item, as a starting point the writer replaces. Same for `description`.


def listing_data(dev: dict, payload: dict) -> dict:
    """One development, as the Headless `Listings` collection wants it.

    Every value is a fact the catalog holds. Nothing is inferred from prose: a
    missing bedroom count stays `None` rather than being guessed.
    """
    structured = payload.get("structured") or {}
    price = normalize.parse_price_range(structured.get("price_range")) or {}
    rental = _is_rental(dev, structured)

    # Do not publish a deposit as a price.
    #
    # A development can have several price documents: an availability map with no
    # prices beside the real sheet. Only treat the price as a deposit when *every*
    # document says so — one availability map must not suppress a real price.
    notes = [_text(row.get("notes")) for row in db.get_price_sqm_for_dev(dev["slug"])]
    notes = [note for note in notes if note]
    deposit_note = ""
    if notes and all(price_is_a_deposit(note) for note in notes):
        deposit_note = notes[0]
        price = {}
    elif str(structured.get("price_range") or "").strip().casefold().startswith("from"):
        # A "from" price states a floor and no ceiling. Keeping the floor in both
        # ends asserts an upper bound the source never gave.
        price = {**price, "max": None}

    source_currency = _text(price.get("currency") or structured.get("currency") or "").upper()
    low = _number(price.get("min"))
    high = _number(price.get("max"))

    # The live collection states sale prices in USD and rentals in MXN per month.
    # Converting here keeps that convention; the catalog keeps the source value.
    if rental:
        currency = source_currency or "MXN"
    else:
        currency = "USD"
        if source_currency and source_currency != "USD":
            low = _usd(low, source_currency)
            high = _usd(high, source_currency)

    slug = legacy_slug(dev.get("name") or dev["slug"], dev.get("location"))

    # The live collection stores these as lowercase tokens (`villa`), so a
    # differently-cased value would look like a new type in filters.
    #
    # Only the property type belongs here. `unit_types` ("4-Bedroom Villas") is a
    # typology, not a property type; mixing them makes the filter list grow with
    # marketing copy.
    property_types: list[str] = []
    if _text(dev.get("property_type")):
        property_types.append(_text(dev["property_type"]).casefold())

    return {
        "title": _text(dev.get("name")) or dev["slug"],
        "slug": slug,
        "city": _city_slug(dev.get("location")),
        "neighbourhood": _text(dev.get("zone")),
        "propertyTypes": property_types[:6],
        "currency": currency,
        "priceFrom": low,
        "priceTo": high,
        "priceOnRequest": not bool(price.get("has_price")),
        **({"priceNote": deposit_note[:300]} if deposit_note else {}),
        "bedsFrom": _number(structured.get("bedrooms_min")),
        "bedsTo": _number(structured.get("bedrooms_max")),
        "baths": _number(structured.get("bathrooms")),
        "builtArea": _number(payload.get("size_m2_max")) or _number(payload.get("size_m2_min")),
        "latitude": _number(dev.get("gmaps_lat")),
        "longitude": _number(dev.get("gmaps_lng")),
    }


def _usd(amount: float | None, source_currency: str) -> float | None:
    if amount is None:
        return None
    if source_currency == "USD":
        return amount
    from . import currency as currency_module

    converted = currency_module.convert(amount, source_currency, "USD")
    return round(converted, 2) if converted is not None else None


def description_html(text: str) -> str:
    """The catalog's description as the HTML the collection stores.

    The field is typed RICH_TEXT but the live items hold an HTML string (verified
    against existing listings), and the site's `cleanListingHtml` reads it as
    HTML. Paragraphs are escaped and wrapped; nothing is added to the prose.
    """
    clean = _text(text)
    if not clean:
        return ""
    paragraphs = [part.strip() for part in re.split(r"\n\s*\n|\n", clean) if part.strip()]
    if not paragraphs:
        return ""
    escaped = "".join(f"<p>{_escape(part)}</p>" for part in paragraphs)
    return escaped


def _escape(value: str) -> str:
    from html import escape

    return escape(value, quote=False)


def new_item_defaults(rental: bool, structured: dict | None = None) -> dict:
    """What a brand-new listing needs beyond the facts.

    Only used when no item exists. An existing item keeps its own classification,
    and its generated prose, because neither is something the catalog owns.
    """
    description = _text((structured or {}).get("description"))
    # A new listing needs a body or the page is a header and a gallery. The
    # catalog's description is the developer's own text, so it is a starting
    # point, not invented copy.
    body = description_html(description)
    first_sentence = re.split(r"(?<=[.!?])\s", description)[0] if description else ""
    common = {
        "published": True,
        "featured": False,
        "summary": (first_sentence or description)[:600],
        "metaDescription": (first_sentence or description)[:160],
        "description": body,
        "publishedAt": {"$date": _now_iso()},
    }
    if rental:
        return {**common, "saleStatus": "for-rent", "pricePeriod": "month"}
    return {**common, "saleStatus": "presale", "pricePeriod": "total"}


def generated_copy(dev: dict, payload: dict) -> dict:
    """Written copy for a listing that has none, from the shared Wix writer.

    The catalog holds the developer's raw description; the live collection holds
    written copy with an amenities section and specifications. A page built from
    the raw text alone renders as one paragraph, which is what a listing created
    without this step looked like. So a new listing goes through the writer the
    existing ones went through.
    """
    from . import wix_content

    try:
        content = wix_content.get_or_generate(dev, payload)
    except Exception as exc:  # noqa: BLE001 - a writer failure must not lose the facts
        log.warning("copy generation failed for %s: %s", dev.get("slug"), str(exc)[:140])
        return {}
    description = "".join(
        part for part in (content.get("description_html"), content.get("amenities_html")) if part
    )
    return {
        "description": description,
        "metaDescription": _text(content.get("meta_description"))[:160],
        "summary": _plain(content.get("intro_html"))[:600],
    }


def _plain(value: Any) -> str:
    text = re.sub(r"<[^>]+>", " ", str(value or ""))
    return re.sub(r"\s+", " ", text).strip()


def _now_iso() -> str:
    from datetime import datetime, timezone

    return datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%S.000Z")




# ── media ──────────────────────────────────────────────────────────────────
#
# Wix Media has no de-duplication: importing the same bytes twice yields two
# file ids. Every import is therefore matched against the existing library by
# `sourceUrl` first, which also makes a re-run a no-op.
#
# The import answers PENDING with no dimensions, and an IMAGE field written from
# a PENDING descriptor stores width 0 and renders at the wrong size, so a listing
# is only given an image once its file reports READY.

MEDIA_LIBRARY_PATH = "/site-media/v1/files"
MEDIA_IMPORT_PATH = "/site-media/v1/files/import"


def _source_key(url: str) -> str:
    return str(url or "").split("?")[0]


def _fresh_url(url: str) -> str:
    """Re-sign a stored asset URL.

    A publication payload stores the URL that was valid when it was written, and
    those signatures expire (the `exp` parameter). Reading a month-old payload
    therefore yields 403s, and an importer handed one fetches nothing. Re-signing
    from the path at use time is the only stable form: the path is the fact, the
    signature is not.
    """
    from . import links

    key = _source_key(url)
    base = str(config.PUBLIC_BASE_URL or "").rstrip("/")
    if base and key.startswith(base + "/"):
        return links.make_document_url(key[len(base) + 1:])
    return key


def _media_library() -> dict[str, dict]:
    """Every file in the site's Media Manager, keyed by its source URL.

    A source can have more than one entry: an import that failed leaves a FAILED
    record behind, and a later successful import adds another. The usable one
    wins, because a FAILED entry has no bytes and must never be handed to an
    image field.
    """
    by_source: dict[str, dict] = {}

    def ready(entry: dict | None) -> bool:
        return (entry or {}).get("operationStatus", "").upper() == "READY"

    cursor: str | None = None
    for _ in range(60):
        query = "?query.limit=100" + (f"&query.cursor={urllib.parse.quote(cursor)}" if cursor else "")
        page = _request(f"{MEDIA_LIBRARY_PATH}{query}")
        for file in page.get("files") or []:
            source = _source_key(file.get("sourceUrl") or "")
            if not source:
                continue
            current = by_source.get(source)
            if current is None or (ready(file) and not ready(current)):
                by_source[source] = file
        cursor = (page.get("pagingMetadata") or {}).get("cursors", {}).get("next")
        if not cursor:
            break
    return by_source


def _media_name(base: str) -> str:
    """A stable, unique display name for a source URL.

    Wix returns the cached record when it is asked to import the same name from
    the same source, which means an earlier FAILED import keeps winning. A short
    hash of the source makes the name unique to that file and stable across runs,
    so a re-import creates a fresh record and the next run finds it.
    """
    import hashlib

    name = base.rsplit("/", 1)[-1] or "image"
    stem, dot, ext = name.rpartition(".")
    digest = hashlib.md5(base.encode()).hexdigest()[:8]
    if not dot:
        return f"{name}-{digest}"
    return f"{stem[:80]}-{digest}.{ext}"


def _guess_mime(name: str) -> str:
    lower = str(name or "").lower()
    if lower.endswith((".jpeg", ".jpg")):
        return "image/jpeg"
    if lower.endswith(".png"):
        return "image/png"
    if lower.endswith(".webp"):
        return "image/webp"
    if lower.endswith(".avif"):
        return "image/avif"
    return "image/jpeg"


def import_images(urls: list[str]) -> dict[str, dict]:
    """Make sure each URL exists in Wix Media. Returns base URL -> file.

    Keys are the URL without its query string, because the signature (`md5`,
    `exp`) is regenerated on every run and Wix stores the source URL it was
    given. Matching on the full URL would never find what the previous run
    imported.

    Imports go through the bulk endpoint, as the existing migration does: a
    single import per file in quick succession gets rate-limited and comes back
    FAILED with no bytes, which is worse than not importing at all because the
    entry then looks present.
    """
    wanted: dict[str, str] = {}
    for url in urls:
        base = _source_key(url)
        if base and base not in wanted:
            wanted[base] = _fresh_url(url)
    if not wanted:
        return {}

    def is_ready(entry: dict | None) -> bool:
        return (entry or {}).get("operationStatus", "").upper() == "READY"

    def needs_import(entry: dict | None) -> bool:
        # FAILED means an earlier attempt left an entry with no bytes; treating
        # it as "already imported" is how a broken file survives.
        return entry is None or not is_ready(entry)

    library = _media_library()
    pending = {base: signed for base, signed in wanted.items() if needs_import(library.get(base))}

    for _attempt in range(3):
        if not pending:
            break
        items = list(pending.items())
        for start in range(0, len(items), 20):
            chunk = items[start:start + 20]
            requests = []
            for base, signed in chunk:
                requests.append({
                    "url": signed,
                    "mimeType": _guess_mime(base),
                    "displayName": _media_name(base),
                })
            try:
                _request("/site-media/v1/bulk/files/import", method="POST",
                         body={"importFileRequests": requests})
            except HeadlessSyncError as exc:
                log.warning("bulk import failed (%s); importing individually", str(exc)[:100])
                for base, signed in chunk:
                    try:
                        _request(MEDIA_IMPORT_PATH, method="POST", body={
                            "url": signed,
                            "mimeType": _guess_mime(base),
                            "displayName": _media_name(base),
                        })
                    except HeadlessSyncError as single:
                        log.warning("import failed for %s: %s",
                                    base.rsplit("/", 1)[-1], str(single)[:100])

        # Settle: an import answers PENDING, and a descriptor built from a
        # PENDING file stores width 0 and renders at the wrong size.
        for _round in range(12):
            library = _media_library()
            if all(is_ready(library.get(base)) for base in pending):
                break
            import time as _time
            _time.sleep(10)
        library = _media_library()
        pending = {base: signed for base, signed in pending.items()
                   if not is_ready(library.get(base))}

    usable: dict[str, dict] = {}
    for base in wanted:
        file = library.get(base)
        if not is_ready(file):
            log.warning("media not usable after import: %s", base.rsplit("/", 1)[-1])
            continue
        width = (((file.get("media") or {}).get("image") or {}).get("image") or {}).get("width")
        if not width:
            log.warning("media has no dimensions, skipping: %s", base.rsplit("/", 1)[-1])
            continue
        usable[base] = file
    return usable


def _image_value(file: dict, alt: str) -> dict | None:
    if not file:
        return None
    image = ((file.get("media") or {}).get("image") or {}).get("image") or {}
    width = image.get("width") or 0
    height = image.get("height") or 0
    name = urllib.parse.quote(str(file.get("displayName") or "image"))
    return {
        "id": file.get("id"),
        "url": file.get("url"),
        "uri": f"wix:image://v1/{file.get('id')}/{name}#originWidth={width}&originHeight={height}",
        "filename": file.get("displayName"),
        "width": width,
        "height": height,
        "altText": str(alt or file.get("displayName") or "")[:1000],
    }


def listing_media(payload: dict, *, limit: int = 12) -> dict:
    """`heroImage` and `gallery` for one development, from the catalog gallery."""
    gallery = [item for item in (payload.get("gallery") or []) if isinstance(item, dict)]
    urls = [str(item.get("url") or "") for item in gallery if item.get("url")]
    if not urls:
        return {}
    files = import_images(urls[:limit])
    values = []
    for item in gallery[:limit]:
        value = _image_value(files.get(_source_key(item.get("url") or "")),
                             str(item.get("caption") or ""))
        if value:
            values.append(value)
    if not values:
        return {}
    return {"heroImage": values[0], "gallery": values}

# ── read / write ───────────────────────────────────────────────────────────

def find_by_slug(slug: str) -> dict | None:
    body = {
        "dataCollectionId": config.WIX_HEADLESS_LISTINGS_COLLECTION,
        "query": {
            "filter": {"slug": {"$eq": slug}},
            "paging": {"limit": 1},
        },
    }
    result = _request("/wix-data/v2/items/query", method="POST", body=body)
    items = result.get("dataItems") or []
    return items[0] if items else None


def upsert(data: dict) -> dict:
    """Create or update the listing with this slug. Returns what happened."""
    existing = find_by_slug(data["slug"])
    collection = config.WIX_HEADLESS_LISTINGS_COLLECTION
    if existing:
        item_id = existing.get("id")
        merged = {**(existing.get("data") or {}), **data}
        # Wix rejects an update whose `data._id` is present: the item id belongs
        # on `dataItem.id` only. The system dates are read-only too.
        for system_field in ("_id", "_createdDate", "_updatedDate"):
            merged.pop(system_field, None)
        body = {
            "dataCollectionId": collection,
            "dataItem": {"id": item_id, "data": merged},
        }
        # The item id is in the path for an update; `/items/update` does not exist.
        _request(f"/wix-data/v2/items/{urllib.parse.quote(item_id)}",
                 method="PUT", body=body)
        return {"action": "updated", "id": item_id, "slug": data["slug"]}
    body = {"dataCollectionId": collection, "dataItem": {"data": data}}
    result = _request("/wix-data/v2/items", method="POST", body=body)
    item = (result.get("dataItem") or {})
    return {"action": "created", "id": item.get("id"), "slug": data["slug"]}


def preview(dev_slug: str, *, include_media: bool = False) -> dict:
    """What would be written, without writing it.

    Returns the authoritative facts, the merged item that would be sent, and a
    `diff` against what Wix currently holds. The diff is the point: it makes a
    disagreement visible before anything is published, instead of after.
    """
    dev = db.get_development(dev_slug)
    if not dev:
        raise HeadlessSyncError(f"unknown development: {dev_slug}")
    payload = catalog.build_payload(dev)
    facts = listing_data(dev, payload)
    existing = find_by_slug(facts["slug"])

    media = {}
    if not existing or include_media:
        try:
            media = listing_media(payload)
        except Exception as exc:  # noqa: BLE001 - media must not block the facts
            log.warning("media unavailable for %s: %s", dev_slug, str(exc)[:140])
            media = {}

    if existing:
        live = existing.get("data") or {}
        merged = {**live, **facts}
        if media:
            merged.update(media)
        # Fill a body and a publish date only when the item has none. An existing
        # description is written copy and is never replaced with the developer's
        # raw text; a missing one means the listing was created without it.
        structured = payload.get("structured") or {}
        if not _text(live.get("description")):
            copy = generated_copy(dev, payload)
            body = copy.get("description") or description_html(_text(structured.get("description")))
            if body:
                merged["description"] = body
            for key in ("metaDescription", "summary"):
                if copy.get(key):
                    merged[key] = copy[key]
        if not live.get("publishedAt"):
            merged["publishedAt"] = {"$date": _now_iso()}
        diff = {
            key: {"live": live.get(key), "catalog": value}
            for key, value in facts.items()
            if key in live and live.get(key) != value
        }
        action = "update"
        item_id = existing.get("id")
    else:
        structured = payload.get("structured") or {}
        merged = {**new_item_defaults(_is_rental(dev, structured), structured), **facts}
        if media:
            merged.update(media)
        diff = {}
        action = "create"
        item_id = None

    return {
        "slug": dev_slug,
        "wix_slug": facts["slug"],
        "action": action,
        "existing_id": item_id,
        "facts": facts,
        "media": {"heroImage": bool(media.get("heroImage")),
                  "gallery": len(media.get("gallery") or [])},
        "merged": merged,
        "diff": diff,
    }


def sync_development(dev_slug: str, *, dry_run: bool = True,
                     include_media: bool = True) -> dict:
    if not configured():
        raise HeadlessSyncError(
            "Headless sync is not configured: " + "; ".join(missing_configuration())
        )
    result = preview(dev_slug, include_media=include_media)
    if dry_run:
        return {**result, "written": False}
    written = upsert(result["merged"])
    return {**result, "written": True, "result": written}
