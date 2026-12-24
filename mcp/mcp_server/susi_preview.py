# -*- coding: utf-8 -*-
"""Read-only preview of what a Susi Wix sync would change.

This module never writes to Wix, never calls a model and opens the catalog
read-only. It reads the live Headless ``Listings`` items (or a cached copy / the
snapshot fallback) and reports, per listing, the fields a sync would change and
the defects in that proposal using the same update resolution as
``wix_service.sync_development``.
"""
from __future__ import annotations

import copy
import json
import re
import sqlite3
import time
from datetime import datetime, timezone
from pathlib import Path

from . import catalog, config, db, places, site_text, wix_service

SITE_ID = "susimacdonald"
# The row is written whole from the record (`wix_service.row_body`); only its
# URL is fixed once it exists.
IDENTITY_FIELDS = ("slug",)
_ALL_TEXT_FIELDS = (
    "summary", "summaryEs", "metaDescription", "metaDescriptionEs",
    "description", "descriptionEs", "titleEs",
)
_PAIR_FIELDS = (
    ("summary", "summaryEs"),
    ("metaDescription", "metaDescriptionEs"),
)
_DEFECT_LABELS = {
    "a": "identity field whose final written value differs from the remote value",
    "b": "explicit clear of a non-empty current value",
    "c": "heroImage/gallery entry is a bare string",
    "d": "proposed text fails site_text.check_text",
    "e": "English text without Spanish, or the reverse",
    "f": "create without published: false",
    "g": "create whose slug already exists in the snapshot",
    "h": "proposed price currency differs from current currency without conversion",
}


def open_readonly_db(path: str | Path | None = None) -> sqlite3.Connection:
    """Open the catalog read-only through a ``file:...?mode=ro`` URI."""
    target = Path(path) if path is not None else Path(config.CATALOG_DB)
    uri = f"file:{target.resolve()}?mode=ro"
    conn = sqlite3.connect(uri, uri=True, check_same_thread=False)
    conn.row_factory = sqlite3.Row
    conn.execute("PRAGMA query_only=ON")
    return conn


def fetch_remote_items() -> list[dict]:
    """Read every live ``Listings`` item (published and draft) via Wix query.

    This is a read only: no item write, media import, publish or model call.
    """
    headers = wix_service._headers()
    items: list[dict] = []
    offset = 0
    while True:
        response = wix_service._request(
            wix_service.requests.post,
            f"{config.WIX_API_BASE}/wix-data/v2/items/query",
            headers=headers,
            json={
                "dataCollectionId": config.WIX_LISTINGS_COLLECTION,
                "consistentRead": True,
                "publishPluginOptions": {"includeDraftItems": True},
                "query": {"paging": {"limit": 100, "offset": offset}},
            },
        )
        batch = response.get("dataItems") or []
        items.extend(item for item in batch if isinstance(item, dict))
        if len(batch) < 100:
            break
        offset += len(batch)
    return items


def load_remote_cache(path: str | Path) -> list[dict]:
    raw = json.loads(Path(path).read_text(encoding="utf-8"))
    if isinstance(raw, list):
        return [item for item in raw if isinstance(item, dict)]
    if isinstance(raw, dict):
        for key in ("dataItems", "items", "rows"):
            value = raw.get(key)
            if isinstance(value, list):
                return [item for item in value if isinstance(item, dict)]
        if isinstance(raw.get("dataItem"), dict):
            return [raw["dataItem"]]
    raise ValueError(f"no Listings items found in cache {path}")


def _load_snapshot(path: str | Path) -> list[dict]:
    raw = json.loads(Path(path).read_text(encoding="utf-8"))
    if isinstance(raw, list):
        return [row for row in raw if isinstance(row, dict)]
    if isinstance(raw, dict):
        for key in ("dataItems", "items", "rows"):
            value = raw.get(key)
            if isinstance(value, list):
                return [row for row in value if isinstance(row, dict)]
        data = raw.get("dataItem")
        if isinstance(data, dict):
            return [data]
    return []


def _parse_editor_price(text: object) -> tuple[float | None, float | None, str | None]:
    match = re.match(
        r"^\s*\$([\d,]+)(?:\s*-\s*\$([\d,]+))?\s+(USD|MXN|CAD|EUR)\b",
        str(text or ""),
    )
    if not match:
        return None, None, None
    low = float(match.group(1).replace(",", ""))
    high = float(match.group(2).replace(",", "")) if match.group(2) else low
    return low, high, match.group(3)


def _parse_bed(text: object) -> tuple[int | None, int | None]:
    match = re.match(r"^\s*(\d+)\s*(?:-\s*(\d+))?\s*$", str(text or ""))
    if not match:
        return None, None
    low = int(match.group(1))
    high = int(match.group(2)) if match.group(2) else low
    return low, high


def _remote_row(row: dict) -> dict:
    """View of a remote row.

    Live ``Listings`` items are the typed shape and are used as-is. The site
    snapshot fallback is Editor-shaped; only then are the deterministic
    ``listing-rows.mjs`` derivations translated back for comparison.
    """
    data = row.get("data") if isinstance(row.get("data"), dict) else row
    item_id = row.get("id") or row.get("_id") or data.get("_id") or data.get("id")
    slug = data.get("slug")
    if not slug:
        link = str(data.get("link-recipes-title") or "")
        if link:
            slug = link.rstrip("/").rsplit("/", 1)[-1]
    editor = any(key in data for key in (
        "link-recipes-title", "shortDescription", "mediagallery", "housingType",
        "introduction2",
    ))
    current = dict(data)
    if editor:
        def setif(key, value):
            if key not in data:
                current[key] = value

        if slug is not None:
            setif("slug", slug)
        setif("summary", data.get("shortDescription", ""))
        setif("summaryEs", data.get("summaryEs", ""))
        setif("metaDescription", data.get("metaDescription", ""))
        setif("metaDescriptionEs", data.get("metaDescriptionEs", ""))
        setif("description", data.get("introduction2", ""))
        setif("descriptionEs", data.get("descriptionEs", ""))
        setif("propertyTypes", data.get("housingType"))
        setif("heroImage", data.get("image"))
        if "gallery" not in data and (
            "mediagallery" in data or "mediaGalleryBottom" in data
        ):
            current["gallery"] = (
                data.get("mediagallery") or data.get("mediaGalleryBottom") or []
            )
        address = data.get("address")
        if isinstance(address, dict):
            if "address" not in data:
                current["address"] = address.get("formatted") or ""
            location = address.get("location")
            if isinstance(location, dict):
                if "latitude" not in data and location.get("latitude") is not None:
                    current["latitude"] = location.get("latitude")
                if "longitude" not in data and location.get("longitude") is not None:
                    current["longitude"] = location.get("longitude")
        setif("neighbourhood", data.get("location1"))
        bed_from, bed_to = _parse_bed(data.get("bed"))
        if bed_from is not None:
            setif("bedsFrom", bed_from)
            if bed_to is not None and bed_to != bed_from:
                setif("bedsTo", bed_to)
        bath = data.get("bath")
        if bath not in (None, "") and "baths" not in data:
            try:
                current["baths"] = float(bath)
            except (TypeError, ValueError):
                pass
        low, high, currency = _parse_editor_price(data.get("price"))
        if low is not None:
            setif("priceFrom", low)
            if high is not None and high != low:
                setif("priceTo", high)
            setif("priceOnRequest", False)
            if currency and not data.get("currency"):
                current["currency"] = currency
        elif str(data.get("price") or "").strip() == "":
            setif("priceOnRequest", True)
        setif("priceNote", data.get("priceDetail") or "")
        price_text = str(data.get("price") or "")
        setif("pricePeriod", "month" if "/ month" in price_text else "total")
        status = str(data.get("_publishStatus") or "").strip().upper()
        if status:
            setif("published", status != "DRAFT")
        setif("warning", data.get("bar") if "bar" in data else data.get("warning"))
        setif("warningEs", data.get("barEs") if "barEs" in data else data.get("warningEs"))
        setif("notice", data.get("notice", ""))
        setif("noticeEs", data.get("noticeEs", ""))
    return {
        "item_id": str(item_id) if item_id else None,
        "slug": str(slug).strip() if slug else None,
        "current": current,
        "item": {"id": item_id, "data": current} if item_id else {"data": current},
        "raw": data,
        "editor_shaped": editor,
    }


def _site_facts(dev: dict, payload: dict) -> dict:
    """The facts ``site_text`` writes from: the projection's, as every writer.

    The projection reads the current sources (``include_published=False``), the
    same facts the row's labels and figures come from, so the text never names
    an amenity or layout the page does not show. ``payload`` is only the
    fallback for a listing the projection refuses (a rental).
    """
    from . import ingestion_projection

    try:
        projected = ingestion_projection.project_listing(dev["slug"], 1)
        facts = (projected.get("item") or {}).get("facts")
        if isinstance(facts, dict):
            return facts
    except ValueError:
        pass

    structured = payload.get("structured") or {}
    development = payload.get("development") or {}
    developer = ingestion_projection._clean_text(
        development.get("developer")
        or structured.get("developer_name")
        or dev.get("developer")
    )
    property_types = ingestion_projection._property_types(
        structured.get("property_type")
        or development.get("property_type")
        or dev.get("property_type")
    )
    geo = payload.get("geography") if isinstance(payload.get("geography"), dict) else {}
    if not geo:
        geo = places.geography(dev, structured)
    city = geo.get("city") if isinstance(geo.get("city"), dict) else {}
    town_slug = (
        ingestion_projection._clean_text(city.get("place_id"))
        if city.get("status") == "resolved" else None
    )
    neighbourhood = (
        geo.get("neighbourhood") if isinstance(geo.get("neighbourhood"), dict) else {}
    )
    neighbourhood_slug = (
        ingestion_projection._clean_text(neighbourhood.get("place_id"))
        if neighbourhood.get("status") == "resolved" else None
    )
    area = (
        places.default_vocabulary().get(neighbourhood_slug)
        if neighbourhood_slug else None
    )
    if not town_slug or not area or area.parent_id != town_slug:
        neighbourhood_slug = None
    if neighbourhood_slug and re.fullmatch(r"region-\d+", neighbourhood_slug):
        neighbourhood_slug = None
    raw_unit_types = structured.get("unit_types")
    if isinstance(raw_unit_types, (list, tuple)):
        unit_types = ", ".join(
            str(item).strip() for item in raw_unit_types if str(item).strip()
        ) or None
    else:
        unit_types = ingestion_projection._clean_text(raw_unit_types)
    return {
        "developer": developer,
        "propertyTypes": property_types,
        "townSlug": town_slug,
        "neighbourhoodSlug": neighbourhood_slug,
        "bedroomsMin": ingestion_projection._positive_int(
            structured.get("bedrooms_min")),
        "bedroomsMax": ingestion_projection._positive_int(
            structured.get("bedrooms_max")),
        "sizeM2Min": ingestion_projection._number(
            structured.get("size_m2_min", payload.get("size_m2_min"))),
        "sizeM2Max": ingestion_projection._number(
            structured.get("size_m2_max", payload.get("size_m2_max"))),
        "bathrooms": ingestion_projection._number(structured.get("bathrooms")),
        "lotAreaM2Min": ingestion_projection._number(
            structured.get("lot_area_m2_min", payload.get("lot_area_m2_min"))),
        "lotAreaM2Max": ingestion_projection._number(
            structured.get("lot_area_m2_max", payload.get("lot_area_m2_max"))),
        "totalUnits": ingestion_projection._positive_int(
            structured.get("total_units")),
        "unitTypes": unit_types,
        "amenities": ingestion_projection._amenities(structured),
    }


def _generated_content_from_frozen(frozen: dict | None, name: str) -> dict:
    if not isinstance(frozen, dict):
        return {}
    generated: dict = {}
    english = frozen.get("en") if isinstance(frozen.get("en"), dict) else {}
    spanish = frozen.get("es") if isinstance(frozen.get("es"), dict) else {}
    if str(english.get("summary") or "").strip():
        generated["intro_html"] = str(english["summary"])
    if str(english.get("brief") or "").strip():
        generated["meta_description"] = str(english["brief"])
    es_map: dict = {}
    if str(spanish.get("summary") or "").strip():
        es_map["intro_html"] = str(spanish["summary"])
        es_map["seo_title"] = name
    if str(spanish.get("brief") or "").strip():
        es_map["meta_description"] = str(spanish["brief"])
    if es_map:
        generated["es"] = es_map
    return generated


def _is_empty(value: object) -> bool:
    if value is None:
        return True
    if isinstance(value, str):
        return not value.strip()
    if isinstance(value, (list, tuple, dict, set)):
        return not value
    return False


def _bare_media_entries(fields: dict) -> list[str]:
    bare: list[str] = []
    hero = fields.get("heroImage")
    if isinstance(hero, str) and hero.strip():
        bare.append("heroImage")
    gallery = fields.get("gallery")
    if isinstance(gallery, list):
        if any(isinstance(entry, str) for entry in gallery):
            bare.append("gallery")
    return bare


def _source_price_currency(payload: dict) -> str | None:
    structured = payload.get("structured") or {}
    price = structured.get("price")
    if isinstance(price, dict) and price.get("currency"):
        return str(price.get("currency") or "").strip().upper() or None
    if structured.get("currency"):
        return str(structured.get("currency") or "").strip().upper() or None
    return None


def _defect(kind: str, detail: str, **extra) -> dict:
    item = {"kind": kind, "detail": detail}
    item.update(extra)
    return item


def _preview_one(
    dev: dict | None,
    remote: dict | None,
    *,
    conn: sqlite3.Connection,
    snapshot_slugs: set[str],
    link: dict | None,
) -> dict:
    if dev is None:
        return {
            "slug": remote["slug"] if remote else None,
            "wix_item_id": remote["item_id"] if remote else None,
            "action": "unmatched_remote",
            "remote_slug": remote["slug"] if remote else None,
            "remote_present": bool(remote),
            "changes": [],
            "defects": [],
        }

    slug = str(dev.get("slug") or "")
    action = "update" if remote is not None else "create"
    wix_item_id = remote["item_id"] if remote else (
        str(link.get("item_id")) if link and link.get("item_id") else None
    )
    current = copy.deepcopy(remote["current"]) if remote else {}
    item = remote["item"] if remote else None
    live_data = wix_service._item_data(item or {})

    # The write states today's price, not the one the publication froze
    # (`catalog.with_current_price`); the preview must check the same row.
    payload = catalog.with_current_price(dev, catalog.build_payload(dev))
    name = str(dev.get("name") or slug).strip()
    facts = _site_facts(dev, payload)
    frozen = site_text.frozen_site_text(
        slug, name, facts, SITE_ID, conn=conn,
    )
    generated = _generated_content_from_frozen(frozen, name)
    raw_fields = wix_service.build_listings_fields(
        dev, payload, generated_content=generated,
    )
    raw_fields = copy.deepcopy(raw_fields) if isinstance(raw_fields, dict) else {}

    defects: list[dict] = []

    # (f) a create must carry published: false.
    if action == "create" and raw_fields.get("published") is not False:
        defects.append(_defect(
            "f",
            f"create published={raw_fields.get('published')!r} instead of false",
        ))

    # (g) a create whose slug already exists remotely.
    proposed_slug = raw_fields.get("slug")
    if action == "create" and proposed_slug and str(proposed_slug) in snapshot_slugs:
        defects.append(_defect(
            "g", f"create slug {proposed_slug!r} already exists in snapshot",
            slug_hit=str(proposed_slug),
        ))

    # (h) price currency mismatch without conversion.
    proposed_currency = str(raw_fields.get("currency") or "").strip().upper()
    current_currency = str(current.get("currency") or "").strip().upper()
    if proposed_currency and current_currency and proposed_currency != current_currency:
        source_currency = _source_price_currency(payload)
        has_price = any(raw_fields.get(key) is not None for key in (
            "priceFrom", "priceTo",
        ))
        if has_price:
            unconverted = (
                source_currency == proposed_currency
                or proposed_currency != "USD"
            )
            if unconverted:
                defects.append(_defect(
                    "h",
                    f"proposed price currency {proposed_currency} differs from "
                    f"current {current_currency} without conversion",
                    current=current_currency, proposed=proposed_currency,
                ))

    # (c) bare-string media entries in the proposed write.
    for field in _bare_media_entries(raw_fields):
        defects.append(_defect(
            "c", f"{field} contains a bare string instead of a media object",
            field=field, source="proposed",
        ))

    # Build the proposal before the shared update resolution.
    proposed_fields = dict(raw_fields)
    for field in _ALL_TEXT_FIELDS:
        proposed_fields.pop(field, None)
    for field in ("warning", "warningEs"):
        proposed_fields.pop(field, None)
    if action == "create":
        proposed_fields["published"] = False

    # Per-site frozen text only: summary -> summary/summaryEs,
    # brief -> metaDescription/metaDescriptionEs. The row is written whole, so
    # the text is all of it, never a fill of empty fields. A withdrawn row
    # (no publication, expired source) carries none.
    text_proposed = False
    withdrawn = action == "update" and wix_service.is_withdrawn(slug)
    if withdrawn:
        proposed_fields = wix_service.withdrawn_row(proposed_fields, live_data)
    if isinstance(frozen, dict) and not withdrawn:
        english = frozen.get("en") if isinstance(frozen.get("en"), dict) else {}
        spanish = frozen.get("es") if isinstance(frozen.get("es"), dict) else {}
        values = {
            "summary": english.get("summary"),
            "summaryEs": spanish.get("summary"),
            "metaDescription": english.get("brief"),
            "metaDescriptionEs": spanish.get("brief"),
        }
        for field, value in values.items():
            if not isinstance(value, str) or not value.strip():
                continue
            proposed_fields[field] = value
            text_proposed = True

        if text_proposed:
            check_copy = {
                "en": {
                    "summary": str(english.get("summary") or ""),
                    "brief": str(english.get("brief") or ""),
                },
                "es": {
                    "summary": str(spanish.get("summary") or ""),
                    "brief": str(spanish.get("brief") or ""),
                },
            }
            findings = site_text.check_text(
                check_copy, site_text.text_facts(facts), name,
            )
            for finding in findings:
                defects.append(_defect(
                    "d", str(finding), finding=str(finding),
                ))

            # (e) one language without the other.
            for english_field, spanish_field in _PAIR_FIELDS:
                english_present = (
                    english_field in proposed_fields
                    or not _is_empty(current.get(english_field))
                )
                spanish_present = (
                    spanish_field in proposed_fields
                    or not _is_empty(current.get(spanish_field))
                )
                if english_present and not spanish_present:
                    defects.append(_defect(
                        "e",
                        f"{english_field} present without {spanish_field}",
                        field=english_field,
                    ))
                elif spanish_present and not english_present:
                    defects.append(_defect(
                        "e",
                        f"{spanish_field} present without {english_field}",
                        field=spanish_field,
                    ))

    # Use the exact update resolution from sync_development.
    subject_kind = wix_service._payload_subject_kind(payload)
    resolved_fields, identity = wix_service.resolve_update(
        item, proposed_fields, payload, dev, link, subject_kind, None,
    )
    live_data = wix_service._item_data(item or {})

    # (a) an identity field whose final written value differs from remote.
    if action == "update":
        for field in IDENTITY_FIELDS:
            written = identity.get(field, resolved_fields.get(field))
            if wix_service._differs(live_data.get(field), written):
                defects.append(_defect(
                    "a",
                    f"identity field {field!r} would change from "
                    f"{live_data.get(field)!r} to {written!r} on update",
                    field=field,
                ))

    # The preview's changes are exactly what the write sends: the whole row
    # (`wix_service.row_body`), so a field the record no longer states clears.
    body = wix_service.row_body(resolved_fields, identity)
    live_keys = {key for key in live_data if not key.startswith("_")}
    if item is not None and isinstance(live_data.get("gallery"), list):
        # Photos are imported by the write, not projected here.
        for key in ("heroImage", "gallery"):
            if key in live_data:
                body.setdefault(key, live_data[key])
    changes = []
    for field in sorted(live_keys | set(body)):
        value = body.get(field)
        live_value = live_data.get(field)
        if not wix_service._differs(live_value, value):
            continue
        if _is_empty(value) and not _is_empty(live_value):
            kind = "clear"
        elif _is_empty(live_value) and not _is_empty(value):
            kind = "add"
        else:
            kind = "change"
        changes.append({
            "field": field,
            "current": live_value,
            "proposed": value,
            "kind": kind,
        })

    return {
        "slug": slug,
        "wix_item_id": wix_item_id,
        "action": action,
        "remote_slug": remote["slug"] if remote else None,
        "remote_present": bool(remote),
        "source_gallery_count": len(payload.get("gallery") or []),
        "changes": changes,
        "defects": defects,
    }


def preview_all(
    snapshot_path: str | Path = (
        "/home/admin/susimacdonald-headless/data/snapshot/Listings.json"
    ),
    conn: sqlite3.Connection | None = None,
    slugs: list[str] | None = None,
    *,
    remote_items: list[dict] | None = None,
    remote_source: str | None = None,
) -> dict:
    """Preview every update/create/remote row without writing anything."""
    started = time.time()
    owns_conn = conn is None
    if conn is None:
        conn = open_readonly_db()
    if getattr(conn, "row_factory", None) is None:
        conn.row_factory = sqlite3.Row

    previous_conn = getattr(db._local, "conn", None)
    db._local.conn = conn
    try:
        if remote_items is not None:
            source_rows = list(remote_items)
            source_label = remote_source or "remote_items"
        else:
            source_rows = _load_snapshot(snapshot_path)
            source_label = remote_source or f"snapshot:{snapshot_path}"
        views = [_remote_row(row) for row in source_rows]
        by_id = {
            view["item_id"]: view for view in views if view["item_id"]
        }
        by_slug = {
            view["slug"]: view for view in views if view["slug"]
        }
        snapshot_slugs = set(by_slug)

        # Listing-target links (the Headless Listings collection; retired or
        # foreign links are not sync targets).
        all_links = [
            dict(row) for row in conn.execute(
                "SELECT * FROM wix_links ORDER BY dev_slug"
            ).fetchall()
        ]
        listing_links: dict[str, dict] = {}
        for link in all_links:
            collection = str(link.get("collection_id") or "").strip()
            state = str(link.get("link_state") or "").strip().casefold()
            if collection and collection != "Listings":
                continue
            if state == "retired":
                continue
            listing_links[str(link.get("dev_slug") or "")] = link

        matched_remote_ids: set[str] = set()
        rows: list[dict] = []
        missing_from_snapshot: list[dict] = []
        wanted = list(dict.fromkeys(str(item) for item in (slugs or []) if item))

        if wanted:
            for slug in wanted:
                dev = db.get_development(slug)
                link = listing_links.get(slug)
                remote = None
                if link and link.get("item_id"):
                    remote = by_id.get(str(link["item_id"]))
                    if remote is not None:
                        matched_remote_ids.add(remote["item_id"])
                if dev is None:
                    if remote is None:
                        remote = by_slug.get(slug)
                    if remote is None:
                        continue
                    rows.append(_preview_one(
                        None, remote, conn=conn,
                        snapshot_slugs=snapshot_slugs,
                        link=link,
                    ))
                    continue
                if link and link.get("item_id") and remote is None:
                    missing_from_snapshot.append({
                        "slug": slug,
                        "wix_item_id": str(link.get("item_id")),
                        "link_state": link.get("link_state"),
                    })
                rows.append(_preview_one(
                    dev, remote, conn=conn,
                    snapshot_slugs=snapshot_slugs, link=link,
                ))
        else:
            for slug, link in listing_links.items():
                dev = db.get_development(slug)
                if dev is None:
                    continue
                remote = None
                if link.get("item_id"):
                    remote = by_id.get(str(link["item_id"]))
                    if remote is not None:
                        matched_remote_ids.add(remote["item_id"])
                    else:
                        missing_from_snapshot.append({
                            "slug": slug,
                            "wix_item_id": str(link.get("item_id")),
                            "link_state": link.get("link_state"),
                        })
                rows.append(_preview_one(
                    dev, remote, conn=conn,
                    snapshot_slugs=snapshot_slugs, link=link,
                ))
            for remote in views:
                if remote["item_id"] in matched_remote_ids:
                    continue
                rows.append(_preview_one(
                    None, remote, conn=conn,
                    snapshot_slugs=snapshot_slugs, link=None,
                ))

        updates = sum(1 for row in rows if row["action"] == "update")
        creates = sum(1 for row in rows if row["action"] == "create")
        unmatched = sum(
            1 for row in rows if row["action"] == "unmatched_remote")
        changed_fields: dict[str, int] = {}
        defect_counts = {kind: 0 for kind in _DEFECT_LABELS}
        defect_examples: dict[str, list[str]] = {
            kind: [] for kind in _DEFECT_LABELS
        }
        for row in rows:
            for change in row["changes"]:
                field = change["field"]
                changed_fields[field] = changed_fields.get(field, 0) + 1
            for defect in row["defects"]:
                kind = defect["kind"]
                defect_counts[kind] = defect_counts.get(kind, 0) + 1
                if kind in defect_examples and row.get("slug"):
                    slug = row["slug"]
                    if slug not in defect_examples[kind] and len(
                        defect_examples[kind]
                    ) < 3:
                        defect_examples[kind].append(slug)

        return {
            "snapshot_path": str(snapshot_path),
            "remote_source": source_label,
            "remote_item_count": len(source_rows),
            "generated_at": datetime.now(timezone.utc).isoformat(),
            "runtime_seconds": round(time.time() - started, 3),
            "totals": {
                "rows": len(rows),
                "updates": updates,
                "creates": creates,
                "unmatched_remote": unmatched,
                "changed_fields": dict(sorted(changed_fields.items())),
                "defects_by_kind": defect_counts,
                "defect_examples": defect_examples,
                "missing_from_snapshot": missing_from_snapshot,
            },
            "rows": rows,
            "unmatched_remote": [
                row["slug"] for row in rows
                if row["action"] == "unmatched_remote"
            ],
            "missing_from_snapshot": missing_from_snapshot,
            "defect_labels": _DEFECT_LABELS,
        }
    finally:
        db._local.conn = previous_conn
        if owns_conn:
            conn.close()
