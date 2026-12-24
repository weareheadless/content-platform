# -*- coding: utf-8 -*-
"""Ensure the Headless `Listings` collection has the fields the adapter writes.

The field map in `wix_service.build_listings_fields` can emit a field the live
collection does not have yet; Wix then rejects the whole item write. This script
is the explicit, idempotent provisioning step: it reads the collection schema and
creates only the missing fields.

Dry run is the default and never writes. `--apply` creates the missing fields.

Usage:
    python scripts/ensure_wix_listing_fields.py            # report only
    python scripts/ensure_wix_listing_fields.py --apply    # create what is missing
"""
from __future__ import annotations

import argparse
import sys
from pathlib import Path
from urllib.parse import quote

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

from mcp_server import config, wix_service  # noqa: E402

# Fields the adapter writes that must exist in the live collection. Add a field
# here when `build_listings_fields` starts emitting one.
FIELDS = [
    {"key": "priceHistory", "displayName": "Price history", "type": "TEXT"},
    {"key": "priceShape", "displayName": "Price shape", "type": "SHORT_TEXT"},
    # Phase 3b (plan §6 "What a listing shows").
    {"key": "amenities", "displayName": "Amenities", "type": "ARRAY_STRING"},
    {"key": "amenitiesEs", "displayName": "Amenities (ES)", "type": "ARRAY_STRING"},
    {"key": "pricePerSqmFrom", "displayName": "Price per m2 from", "type": "NUMBER"},
    {"key": "pricePerSqmTo", "displayName": "Price per m2 to", "type": "NUMBER"},
    {"key": "priceListDate", "displayName": "Price list date", "type": "TEXT"},
    {"key": "availableUnits", "displayName": "Available units (JSON)", "type": "TEXT"},
    {"key": "salesProgress", "displayName": "Sales progress (JSON)", "type": "TEXT"},
    {"key": "builtAreaFrom", "displayName": "Built area from", "type": "NUMBER"},
]


def collection_url() -> str:
    collection = quote(str(config.WIX_LISTINGS_COLLECTION), safe="")
    return f"{config.WIX_API_BASE}/wix-data/v2/collections/{collection}"


def collection_fields() -> list[dict]:
    """The field definitions the live collection already has."""
    response = wix_service._request(
        wix_service.requests.get,
        collection_url(),
        headers=wix_service._headers(),
    )
    collection = response.get("collection") or response.get("dataCollection") or {}
    return [field for field in (collection.get("fields") or []) if isinstance(field, dict)]


def create_field(field: dict) -> dict:
    """Create one field on the collection.

    The Data Collections API adds a field through `create-field`, not a
    `/fields` sub-resource (that returns 404); `update-field` only modifies an
    existing one. This is the call the `developer` fields were added with.
    """
    return wix_service._request(
        wix_service.requests.post,
        f"{config.WIX_API_BASE}/data/v2/collections/create-field",
        headers=wix_service._headers(),
        json={"dataCollectionId": str(config.WIX_LISTINGS_COLLECTION), "field": {
            "key": field["key"],
            "displayName": field["displayName"],
            "type": field["type"],
        }},
    )


def ensure(*, apply: bool = False, logger=print) -> dict:
    """Report the missing fields and, with ``apply``, create them."""
    present = {str(field.get("key")) for field in collection_fields() if field.get("key")}
    planned: list[str] = []
    created: list[str] = []
    already: list[str] = []
    for field in FIELDS:
        key = field["key"]
        if key in present:
            already.append(key)
            logger(f"already present: {key}")
            continue
        if not apply:
            planned.append(key)
            logger(f"planned: {key} ({field['type']}, {field['displayName']})")
            continue
        create_field(field)
        created.append(key)
        logger(f"created: {key} ({field['type']}, {field['displayName']})")
    logger(
        f"planned={len(planned)} created={len(created)} "
        f"already_present={len(already)}"
    )
    return {"planned": planned, "created": created, "already_present": already}


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument(
        "--apply", action="store_true",
        help="create the missing fields (default: report only)",
    )
    args = parser.parse_args(argv)
    missing = wix_service.missing_configuration()
    if missing:
        print(f"Wix is not configured: {', '.join(missing)}", file=sys.stderr)
        return 2
    # Schema provisioning is not listing content, but a held consumer is not
    # written to at all — the same rule the sync path enforces, so nobody
    # releases inventory by first changing the collection underneath it.
    if args.apply and wix_service.delivery_hold(None):
        hold = wix_service.delivery_hold(None)
        print(wix_service.delivery_hold_error(hold), file=sys.stderr)
        return 2
    ensure(apply=args.apply)
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
