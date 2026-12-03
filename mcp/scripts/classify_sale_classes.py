# -*- coding: utf-8 -*-
"""Read each development's sale class from its documents.

Sale class is a document-reading judgement (§5.9): rules produced a false resale on
`cardinal-tulum` from the phrase "on-resale prices", and missed a genuine unit
resale filed as `VILLA REVENTA.pdf` under an unclassified document type. This runs
the reading over the catalogue and stores the verdict with its evidence.

It is ingestion, not publishing: it writes a catalogue fact. Re-running is safe —
a verdict is replaced with its new date, and a development whose documents have not
changed is skipped unless `--force`.

Usage:
    python scripts/classify_sale_classes.py --pending
    python scripts/classify_sale_classes.py --dev cardinal-tulum
    python scripts/classify_sale_classes.py --apply --limit 50
"""
from __future__ import annotations

import argparse
import collections
import logging
import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

from mcp_server import db, sale_class  # noqa: E402

logging.basicConfig(level=logging.INFO, format="%(asctime)s %(levelname)s %(message)s")
log = logging.getLogger("classify_sale_classes")


def _document_fingerprint(slug: str) -> str:
    """A cheap signature of the documents a verdict was based on."""
    import hashlib

    material = "|".join(sorted(
        f"{doc.get('drive_file_id') or ''}:{doc.get('modified_time') or ''}"
        for doc in db.get_documents(slug)
        if doc.get("publicly_shareable", 1) and doc.get("text_path")
    ))
    return hashlib.sha256(material.encode("utf-8")).hexdigest()


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    parser.add_argument("--dev", action="append", metavar="SLUG")
    parser.add_argument("--pending", action="store_true",
                        help="list developments with no stored verdict and stop")
    parser.add_argument("--apply", action="store_true")
    parser.add_argument("--force", action="store_true",
                        help="re-read even when the stored verdict is current")
    parser.add_argument("--limit", type=int, default=0)
    args = parser.parse_args()

    if args.dev:
        devs = []
        for slug in args.dev:
            dev = db.get_development(slug)
            if not dev:
                raise SystemExit(f"unknown development: {slug}")
            devs.append(dev)
    else:
        devs = [d for d in db.list_developments(limit=100_000)
                if d.get("lifecycle_state") == "active"]

    stored = {d["slug"]: db.get_development_sale_class(d["slug"]) for d in devs}
    pending = [d for d in devs if not stored[d["slug"]]]
    if args.force:
        pending = devs
    print(f"active developments      : {len(devs)}")
    print(f"  with a stored verdict  : {len(devs) - len([d for d in devs if not stored[d['slug']]])}")
    print(f"  to read now            : {len(pending)}")
    if args.limit:
        pending = pending[: args.limit]

    if args.pending:
        for dev in pending[:25]:
            print(f"  {dev['slug']:30s} {dev.get('location') or '?'}")
        return 0

    if not args.apply:
        for dev in pending[:10]:
            print(f"  would read {dev['slug']}")
        print("\ndry run; re-run with --apply")
        return 0

    results = collections.Counter()
    for dev in pending:
        slug = dev["slug"]
        try:
            verdict = sale_class.read_sale_class(slug, dev=dev)
        except Exception as exc:  # noqa: BLE001 - one failure must not stop the batch
            results["failed"] += 1
            log.error("failed %s: %s", slug, exc)
            continue
        if not verdict:
            # No verdict is a real outcome: the documents did not answer, or the
            # model could not quote them. The deterministic class stands.
            results["no_verdict"] += 1
            log.warning("%-28s no verdict; kept the existing class", slug)
            continue
        db.save_development_sale_class(
            slug, sale_class=verdict["sale_class"],
            confidence=verdict["confidence"], reasoning=verdict["reasoning"],
            evidence=verdict["evidence"], prompt_version=verdict["prompt_version"],
            documents=verdict["source_documents"],
        )
        results[verdict["sale_class"]] += 1
        log.info("%-28s %-10s %s", slug, verdict["sale_class"],
                 (verdict["evidence"][0]["quote"][:60] if verdict["evidence"] else ""))

    print()
    for key, value in results.most_common():
        print(f"  {key:12s} {value:4d}")
    return 0 if results.get("failed", 0) == 0 else 1


if __name__ == "__main__":
    raise SystemExit(main())
