#!/usr/bin/env python3
"""Resolve Petrus: one building had two live pages.

Evidence, gathered 2026-12-07:

- `petrus` (catalogue) and `petrus-condos` (phantom record) are the same
  building: identical coordinates (20.6261855, -87.0734423) and the same
  address, Calle 8 Nte 1, Playa del Carmen Centro.
- `petrus` stores `location = "Puerto Morelos"`, which no document supports:
  both brochures say Playa del Carmen twice and Puerto Morelos zero times, and
  `structured.region` is "Playa del Carmen". That wrong city is also why the
  resolver rejected the development's real Playa coordinates ("30 km away").
- `petrus` holds the catalogue data (35 documents, fresh price list 2026-11-09).
  `petrus-condos` holds none (0 documents, expired freshness); its live copy is
  a frozen migration snapshot with a stale USD price.

Owner decision (2026-12-07): keep the Playa page and fix the data behind it.
So: the catalogue record adopts the correctly-placed live item
(`petrus-condos---playa-del-carmen`), its city becomes Playa del Carmen, the
phantom record is archived, and the old `/petrus---puerto-morelos` URL gets a
301 in the headless site (separate commit there).

Idempotent. Dry run by default; `--apply` writes.
"""
from __future__ import annotations

import argparse
import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

from mcp_server import config, db  # noqa: E402

DEV = "petrus"
PHANTOM = "petrus-condos"
ITEM = "ef31f900-a9d6-454e-b5fa-f4bb7155a4b5"
PINNED = {
    "slug": "petrus-condos---playa-del-carmen",
    "city": "playa-del-carmen",
    "sale_status": "presale",
    "currency": "USD",
}
ARCHIVE_REASON = (
    "Duplicate of petrus: same building (identical coordinates and address, "
    "Calle 8 Nte 1, Playa del Carmen Centro). The catalogue record petrus "
    "adopted this record's live Wix item (petrus-condos---playa-del-carmen) on "
    "2026-12-07; this record held no documents."
)


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--apply", action="store_true", help="write the change")
    args = parser.parse_args()

    dev = db.get_development(DEV)
    phantom = db.get_development(PHANTOM)
    link = db.get_wix_link(DEV)
    if not dev or not phantom or not link:
        print("expected petrus, petrus-condos and the petrus link to exist")
        return 1

    steps: list[str] = []
    if dev.get("location") != "Playa del Carmen":
        steps.append(f"location: {dev.get('location')!r} -> 'Playa del Carmen'")
    if link.get("item_id") != ITEM:
        steps.append(f"link: {link.get('item_id')} -> {ITEM}")
    if (link.get("pinned_slug") or "") != PINNED["slug"]:
        steps.append(f"pinned_slug: {link.get('pinned_slug')!r} -> {PINNED['slug']!r}")
    if phantom.get("lifecycle_state") != "archived":
        steps.append(f"archive {PHANTOM}")
    phantom_link = db.get_wix_link(PHANTOM)
    if phantom_link:
        steps.append(f"remove the {PHANTOM} Wix link (its item moves to {DEV})")

    if not steps:
        print("already resolved; nothing to do")
        return 0
    for step in steps:
        print("would:", step)
    if not args.apply:
        print("dry run; re-run with --apply")
        return 0

    if dev.get("location") != "Playa del Carmen":
        db.update_development_fields(DEV, {"location": "Playa del Carmen"})
    if phantom_link:
        # The phantom's link row has to go, not merely be marked: `wix_links` is
        # unique on (site, collection, item), so one live item can belong to one
        # development only. The archived development record keeps the history;
        # the identity moves to `petrus`, which now owns that item.
        with db.transaction() as conn:
            conn.execute("DELETE FROM wix_links WHERE dev_slug=?", (PHANTOM,))
    if link.get("item_id") != ITEM or (link.get("pinned_slug") or "") != PINNED["slug"]:
        # The pin is write-once, so it is cleared deliberately: this is the
        # operator path for changing a live item's identity, not a sync doing it.
        db.clear_wix_link_pins(DEV)
        db.save_wix_link(
            DEV, site_id=config.WIX_LISTINGS_SITE_ID,
            collection_id=config.WIX_LISTINGS_COLLECTION, item_id=ITEM,
            link_state="linked", pinned=PINNED,
        )
    if phantom.get("lifecycle_state") != "archived":
        db.archive_development_record(PHANTOM, ARCHIVE_REASON, archived_by="operator")

    after = db.get_development(DEV)
    link = db.get_wix_link(DEV)
    print("location:", after.get("location"))
    print("link:", link.get("item_id"), link.get("link_state"), link.get("pinned_slug"))
    print("phantom:", db.get_development(PHANTOM).get("lifecycle_state"))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
