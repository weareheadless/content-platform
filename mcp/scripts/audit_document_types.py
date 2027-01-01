#!/usr/bin/env python3
"""Audit and optionally repair document types using already-ingested data.

This is deliberately an offline catalog audit. It reads the SQLite catalog,
stored extraction JSON, and local OCR/text files; it never lists Drive, calls an
LLM, downloads files, or writes to Webflow.

Usage:
    python scripts/audit_document_types.py
    python scripts/audit_document_types.py --apply
    python scripts/audit_document_types.py --dev bojo-luxury --json
"""
from __future__ import annotations

import argparse
import json
import logging
import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

from mcp_server import catalog, classifier, db, extract_info  # noqa: E402

log = logging.getLogger("audit_document_types")


def _missing_price_range(data: dict) -> bool:
    value = data.get("price_range")
    return value in (None, "", "null", "None")


def _reason(doc: dict, effective_type: str, data: dict) -> str:
    filename_type = classifier.classify_file(
        doc.get("drive_name") or "",
        doc.get("drive_path") or "",
        doc.get("mime_type") or "",
    )
    if filename_type == effective_type and filename_type != doc.get("doc_type"):
        return f"explicit filename classification: {filename_type}"
    if (doc.get("doc_type") == "price_list"
            and effective_type == "financing_plan"
            and data.get("financing_plan")
            and _missing_price_range(data)):
        return "payment-plan extraction with no unit-price range"
    return f"effective document type is {effective_type}"


def _review_reason(doc: dict, data: dict) -> str | None:
    if doc.get("doc_type") != "price_list":
        return None
    if not data.get("financing_plan") or not _missing_price_range(data):
        return None
    filename_type = classifier.classify_file(
        doc.get("drive_name") or "",
        doc.get("drive_path") or "",
        doc.get("mime_type") or "",
    )
    if filename_type == "price_list":
        return "financing terms found, but filename explicitly identifies a price list"
    return "financing terms found, but price evidence conflicts with automatic refinement"


def audit(dev_slugs: set[str] | None = None, *, apply: bool = False) -> dict:
    """Return high-confidence corrections and ambiguous rows needing review."""
    corrections = []
    sources = {}
    review = []
    checked_developments = 0
    checked_documents = 0

    for dev in db.list_developments(limit=100000):
        slug = dev["slug"]
        if dev_slugs and slug not in dev_slugs:
            continue
        checked_developments += 1
        for doc in db.get_documents(slug):
            checked_documents += 1
            stored_type = doc.get("doc_type") or "other"
            effective_type = catalog.effective_document_type(slug, doc)
            extraction = extract_info.get_extraction(slug, doc.get("drive_file_id"))
            data = (extraction or {}).get("data") or {}
            extraction_type = (extraction or {}).get("doc_type")

            if effective_type != stored_type:
                sources[slug, doc["drive_file_id"]] = doc
                corrections.append({
                    "dev_slug": slug,
                    "drive_file_id": doc.get("drive_file_id"),
                    "drive_name": doc.get("drive_name"),
                    "stored_type": stored_type,
                    "effective_type": effective_type,
                    "extraction_type": extraction_type,
                    "reason": _reason(doc, effective_type, data),
                })
            elif extraction and extraction_type != effective_type:
                review.append({
                    "dev_slug": slug,
                    "drive_file_id": doc.get("drive_file_id"),
                    "drive_name": doc.get("drive_name"),
                    "stored_type": stored_type,
                    "effective_type": effective_type,
                    "extraction_type": extraction_type,
                    "reason": "extraction type differs from document type",
                })
            else:
                reason = _review_reason(doc, data)
                if reason:
                    review.append({
                        "dev_slug": slug,
                        "drive_file_id": doc.get("drive_file_id"),
                        "drive_name": doc.get("drive_name"),
                        "stored_type": stored_type,
                        "extraction_type": extraction_type,
                        "reason": reason,
                    })

    applied = 0
    if apply:
        for item in corrections:
            slug = item["dev_slug"]
            drive_file_id = item["drive_file_id"]
            effective_type = item["effective_type"]
            if db.update_document_type(slug, drive_file_id, effective_type,
                                       source=sources[slug, drive_file_id]):
                applied += 1

    corrected_slugs = sorted({item["dev_slug"] for item in corrections})
    published_slugs = [
        slug for slug in corrected_slugs
        if db.get_latest_publication_revision(slug, "mcp")
    ]
    return {
        "checked_developments": checked_developments,
        "checked_documents": checked_documents,
        "corrections": corrections,
        "review": review,
        "affected_slugs": corrected_slugs,
        "published_affected_slugs": published_slugs,
        "applied": applied,
    }


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--dev", action="append", default=[],
                        help="Limit the audit to one or more development slugs")
    parser.add_argument("--apply", action="store_true",
                        help="Persist only high-confidence type corrections")
    parser.add_argument("--json", action="store_true",
                        help="Print machine-readable JSON")
    args = parser.parse_args()

    logging.basicConfig(
        level=logging.INFO,
        format="%(asctime)s - %(levelname)s - %(message)s",
    )
    db.init_db()
    result = audit(set(args.dev) or None, apply=args.apply)
    if args.json:
        print(json.dumps(result, ensure_ascii=False, indent=2))
    else:
        print(
            f"Checked {result['checked_documents']} documents across "
            f"{result['checked_developments']} developments."
        )
        print(f"High-confidence corrections: {len(result['corrections'])}")
        print(f"Review candidates: {len(result['review'])}")
        print(f"Applied: {result['applied']}")
        if result["affected_slugs"]:
            print("Affected slugs: " + ", ".join(result["affected_slugs"]))
        if result["published_affected_slugs"]:
            print(
                "Published affected slugs needing targeted republish: "
                + ", ".join(result["published_affected_slugs"])
            )
        for item in result["corrections"]:
            print(
                f"  {item['dev_slug']}: {item['drive_name']} "
                f"{item['stored_type']} -> {item['effective_type']} "
                f"({item['reason']})"
            )
        for item in result["review"]:
            print(
                f"  REVIEW {item['dev_slug']}: {item['drive_name']} "
                f"({item['reason']})"
            )
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
