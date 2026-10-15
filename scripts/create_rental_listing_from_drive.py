#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""Create or update a Wix rental listing from one Google Drive folder URL.

Usage:
    python scripts/create_rental_listing_from_drive.py \
      https://drive.google.com/drive/folders/<folder-id>

The folder name supplies the listing identity. The script ingests/extracts the
source through the catalog, requires one unambiguous monthly rent, then writes
only to the configured Wix collection. It deliberately never runs the scanner,
Webflow listing pipeline, CasaMigo publication, or a CasaMigo document-copy
step. Wix publication follows the existing Wix sync behavior for the target
collection (which may create/update a live item when drafts are disabled).
"""
from __future__ import annotations

import argparse
import json
import logging
import sys
import time
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

from mcp_server import (  # noqa: E402
    catalog, classifier, config, db, development_service, drive,
    job_service, mapping_service, rental_listing, scan_service, sync, wix_content, wix_service,
)

log = logging.getLogger("create_rental_listing_from_drive")
SOURCE_NAME = "rental_drive_url"
ACTOR = "rental-drive-import"
WAIT_SECONDS = 20 * 60
MAX_RENTAL_PHOTO_CANDIDATES = 80


class RentalImportError(RuntimeError):
    """A safe, source-grounded reason a Drive rental could not reach Wix."""


def _is_rental(value) -> bool:
    return str(value or "").strip().casefold() in {
        "rental", "rent", "for rent", "long term rental", "short term rental",
    }


def _wait_for_job(job_id: int | None, *, timeout: int = WAIT_SECONDS,
                  poll_seconds: float = 3.0) -> dict | None:
    if not job_id:
        return None
    deadline = time.monotonic() + timeout
    while time.monotonic() < deadline:
        job = db.get_job(job_id)
        if not job:
            raise RentalImportError(f"catalog job {job_id} disappeared")
        status = job.get("status")
        if status == "succeeded":
            return job
        if status in {"failed", "review_required", "cancelled"}:
            progress = db._decode_json(job.get("progress_json")) or {}
            raise RentalImportError(
                f"{job.get('job_type')} job {job_id} ended as {status}: "
                f"{job.get('error') or progress.get('message') or progress.get('error') or 'no details'}"
            )
        time.sleep(poll_seconds)
    raise RentalImportError(f"timed out waiting for catalog job {job_id}")


def _rental_development(drive_url: str, *, actor: str = ACTOR) -> tuple[dict, dict]:
    folder_id, canonical_url = rental_listing.normalize_drive_folder_url(drive_url)
    folder_name = " ".join((drive.get_folder_name(folder_id) or "").split())
    if not folder_name:
        raise RentalImportError("Drive returned no folder name; cannot create a listing from URL alone")

    mappings = [
        row for row in db.list_drive_mappings()
        if row.get("folder_id") == folder_id and row.get("mapping_state") != "retired"
    ]
    if mappings:
        owner_slugs = sorted({str(row.get("dev_slug")) for row in mappings if row.get("dev_slug")})
        if len(owner_slugs) != 1:
            raise RentalImportError("Drive folder maps to multiple catalog developments; review the mapping")
        dev = db.get_development(owner_slugs[0])
        mapping = db.get_current_drive_mapping(owner_slugs[0]) or max(
            mappings, key=lambda row: (row.get("revision") or 0, row.get("id") or 0),
        )
        if not dev:
            raise RentalImportError("Drive folder mapping has no corresponding development")
        if not _is_rental(dev.get("status")):
            if dev.get("lifecycle_state") != "candidate" or db.get_wix_link(dev["slug"]):
                raise RentalImportError(
                    f"Drive folder is already mapped to non-rental listing {dev['slug']}; "
                    "refusing to convert or overwrite it"
                )
            db.update_development_fields(dev["slug"], {"status": "Rental"})
            dev = db.get_development(dev["slug"]) or dev
        if mapping.get("mapping_state") != "verified":
            active_verify = db.get_active_job("verify_mapping", dev["slug"])
            if active_verify:
                _wait_for_job(active_verify.get("id"))
                mapping = db.get_drive_mapping(mapping["id"]) or mapping
            else:
                mapping = mapping_service.verify_mapping(mapping["id"], actor=actor)
        if mapping.get("mapping_state") != "verified" or mapping.get("folder_kind") != "development_root":
            raise RentalImportError(
                f"Drive folder is not a verified development root: "
                f"{mapping.get('mapping_state')}/{mapping.get('folder_kind')}"
            )
        if not mapping.get("is_current"):
            mapping = mapping_service.promote_mapping(mapping["id"], actor=actor)
        return db.get_development(dev["slug"]) or dev, mapping

    candidate = development_service.create_candidate(
        folder_name, canonical_url, source=SOURCE_NAME,
        metadata={"status": "Rental"}, actor=actor,
    )
    dev = candidate["development"]
    mapping = candidate["mapping"]
    verify_job = candidate.get("job")
    if verify_job:
        _wait_for_job(verify_job.get("id"))
        mapping = db.get_drive_mapping(mapping["id"]) or mapping
    elif mapping.get("mapping_state") != "verified":
        mapping = mapping_service.verify_mapping(mapping["id"], actor=actor)
    if mapping.get("mapping_state") != "verified" or mapping.get("folder_kind") != "development_root":
        raise RentalImportError(
            f"Drive folder failed root verification: {mapping.get('mapping_state')}/"
            f"{mapping.get('folder_kind')}"
        )
    if not mapping.get("is_current"):
        mapping = mapping_service.promote_mapping(mapping["id"], actor=actor)
    return db.get_development(dev["slug"]) or dev, mapping


def _rental_photo_limits(files: list[dict]) -> dict:
    image_candidates = [
        file for file in files
        if str(file.get("mimeType") or "").startswith("image/")
        and file.get("doc_type") not in {
            "brochure", "price_list", "availability_map", "financing_plan",
        }
    ]
    unique = set()
    for file in image_candidates:
        digest = str(file.get("md5Checksum") or "").strip().casefold()
        identity = ("md5", digest) if digest else (
            "id", str(file.get("id") or file.get("path") or file.get("name") or "")
        )
        unique.add(identity)
    photo_count = min(len(unique), MAX_RENTAL_PHOTO_CANDIDATES)
    if not photo_count:
        return {}
    return {
        "max_images": photo_count,
        # Reserve space for the key rental PDF and up to two source videos.
        "max_files": max(config.MAX_FILES_PER_DEV, photo_count + 5),
        "deduplicate_images": True,
    }


def _selected_drive_files(snapshot, *, rental: bool = False) -> tuple[list[dict], dict]:
    if snapshot.status != "complete":
        raise RentalImportError(
            f"Drive source is {snapshot.status}; refusing to use a partial file snapshot"
        )
    files = classifier.classify_documents(list(snapshot.files))
    files = [item for item in files if item.get("doc_type") != "skip"]
    limits = _rental_photo_limits(files) if rental else {}
    selected = classifier.select_files_for_download(
        files, max_files=limits.get("max_files", config.MAX_FILES_PER_DEV),
        max_images=limits.get("max_images", config.MAX_IMAGES_PER_DEV),
        max_other=config.MAX_OTHER_DOCS_PER_DEV,
        max_per_type=config.MAX_DOCS_PER_TYPE,
        deduplicate_images=bool(limits.get("deduplicate_images")),
    )
    return selected, limits


def _catalog_matches_drive(dev: dict, selected: list[dict]) -> bool:
    """Skip duplicate extraction work when the current catalog matches Drive."""
    if dev.get("data_state") != "current":
        return False
    stored = [row for row in db.get_documents(dev["slug"])
              if row.get("publicly_shareable", 1)]
    if not stored:
        return False
    stored_by_id = {str(row.get("drive_file_id") or ""): row for row in stored}
    stored_by_md5: dict[str, list[dict]] = {}
    for row in stored:
        if row.get("md5"):
            stored_by_md5.setdefault(str(row["md5"]), []).append(row)
    if not selected:
        return False
    for item in selected:
        current = stored_by_id.get(str(item.get("id") or ""))
        if current is None and item.get("md5Checksum"):
            current = next((row for row in stored_by_md5.get(str(item["md5Checksum"]), [])
                            if row.get("doc_type_override") or row.get("doc_type") == item.get("doc_type")),
                           None)
        if current is None:
            return False
        if current.get("doc_type_override"):
            item["doc_type"] = current["doc_type_override"]
        if current.get("doc_type") != item.get("doc_type"):
            return False
        source_md5, stored_md5 = item.get("md5Checksum"), current.get("md5")
        if source_md5 and stored_md5:
            if str(source_md5) != str(stored_md5):
                return False
        elif (item.get("modifiedTime") and current.get("modified_time")
              and str(item["modifiedTime"]) != str(current["modified_time"])):
            return False
    return True


def _ingest_and_extract(dev: dict, mapping: dict, *, rental: bool = False) -> dict:
    slug = dev["slug"]
    snapshot = drive.list_folder_snapshot(mapping["folder_id"])
    selected, limits = _selected_drive_files(snapshot, rental=rental)
    if _catalog_matches_drive(dev, selected):
        return {"reused_current_catalog": True, "ingest_job_id": None,
                "extraction": "skipped; Drive snapshot matches current catalog",
                "rental_photos_inspected": len([
                    file for file in selected
                    if str(file.get("mimeType") or "").startswith("image/")
                ])}
    key = f"rental-drive-import:{slug}:{mapping['folder_id']}:{int(time.time())}"
    progress = {"rental_listing": rental, "mapping_id": mapping["id"]}
    progress.update(limits)
    ingest_job = job_service.enqueue(
        "initial_ingest", slug, requested_by=ACTOR,
        progress=progress,
        idempotency_key=key,
    )
    _wait_for_job(ingest_job.get("id"))
    current = db.get_development(slug)
    if not current or current.get("data_state") != "current":
        raise RentalImportError("Drive ingestion completed without current catalog data")
    rental_direct_ingest = False
    if rental and not _catalog_matches_drive(current, selected):
        # A long-running catalog worker may still be on the generic 12-photo
        # budget. The rental pipeline carries its expanded, hash-deduplicated
        # selection explicitly and finishes that selection locally rather than
        # silently accepting a catalog that only contains the first few Drive
        # images.
        from scripts import crawl_basetotal_pdfs

        scan_service.record_snapshot(
            current, snapshot, mapping_revision=mapping.get("revision", 0),
        )
        direct_result = crawl_basetotal_pdfs.process_development(
            dict(current, drive_folder_id=mapping["folder_id"], drive_url=mapping.get("folder_url")),
            snapshot=snapshot,
            max_files=limits["max_files"], max_images=limits["max_images"],
            deduplicate_images=True,
        )
        if direct_result.get("status") != "done":
            raise RentalImportError(
                "expanded rental photo ingestion failed: "
                + str(direct_result.get("error") or direct_result.get("status"))
            )
        scan_service.mark_ingestion_complete(slug)
        current = db.get_development(slug) or current
        rental_direct_ingest = True

    photo_document_count = sum(
        str(document.get("local_path") or "").lower().endswith(
            (".webp", ".jpg", ".jpeg", ".png")
        )
        for document in db.get_documents(slug)
    )
    # Extraction is intentionally the local catalog synchronizer, not the
    # scanner. The scanner performs routine Webflow updates, so it is forbidden
    # in this Wix-only path.
    sync_stats = sync.sync_development(
        current,
        image_caption_limit=photo_document_count if rental else None,
    )
    return {
        "ingest_job_id": ingest_job.get("id"), "extraction": sync_stats,
        "rental_direct_ingest": rental_direct_ingest,
        "rental_photos_inspected": photo_document_count if rental else 0,
    }


def build_rental_payload(dev: dict, payload: dict, documents: list[dict]) -> tuple[dict, dict]:
    """Overlay validated monthly rent while removing sale-price projections."""
    rental_price = rental_listing.extract_monthly_rent(documents)
    if rental_price.get("status") == "conflicting":
        rendered = "; ".join(
            f"{row.get('currency')} {row.get('amount')} per month — "
            f"{row.get('source_document')}: {row.get('source_quote')}"
            for row in rental_price.get("observations", [])
        )
        raise RentalImportError(
            "source documents contain conflicting monthly rent amounts; "
            "resolve them before creating the Wix listing: " + rendered
        )
    if rental_price.get("status") != "found":
        raise RentalImportError(
            "no source-quoted rental amount with an explicit currency was found; "
            "refusing to publish a sale price or invent monthly rent"
        )

    payload = dict(payload or {})
    structured = dict(payload.get("structured") or {})
    source_facts = rental_listing.extract_rental_source_facts(dev["slug"], rental_price)
    for key, value in source_facts.items():
        if structured.get(key) in (None, "", []):
            structured[key] = value
    if not structured.get("description") and rental_price.get("source_id"):
        source_description = source_facts.get("description")
        if source_description:
            structured["description"] = source_description
    structured["listing_type"] = "Rental"
    structured["rental_price"] = rental_price
    structured["monthly_rent_display"] = rental_listing.format_monthly_rent(rental_price)
    structured["rental_terms"] = rental_listing.extract_rental_terms(documents)
    structured["price_range"] = None
    structured["currency"] = rental_price["currency"]
    payload["structured"] = structured
    development = dict(payload.get("development") or {})
    development.update({"status": "Rental", "price_range": None})
    property_type = rental_listing.extract_rental_property_type(dev, documents)
    if property_type:
        development["property_type"] = property_type
        dev["property_type"] = property_type
    region = dev.get("zone") or development.get("zone") or structured.get("region")
    if region:
        development["zone"] = region
        dev["zone"] = region
    city = dev.get("location") or rental_listing.extract_listing_city(dev, documents)
    if city:
        development["location"] = city
        if not dev.get("location"):
            dev["location"] = city
            db.update_development_fields(dev["slug"], {"location": city})
    payload["development"] = development
    dev["status"] = "Rental"
    dev["price_range"] = None
    return payload, rental_price


def create_rental_listing(drive_url: str, *, google_maps_url: str | None = None) -> dict:
    """Run the complete one-input, Wix-only rental creation/update workflow."""
    folder_id, canonical_url = rental_listing.normalize_drive_folder_url(drive_url)
    dev, mapping = _rental_development(canonical_url)
    map_location = rental_listing.resolve_google_maps_url(google_maps_url) if google_maps_url else None
    if map_location:
        db.set_development_gmaps(
            dev["slug"], map_location["latitude"], map_location["longitude"],
            map_url=map_location["url"],
        )
        dev.update({
            "gmaps_lat": map_location["latitude"],
            "gmaps_lng": map_location["longitude"],
            "gmaps_url": map_location["url"],
        })
    if not mapping or mapping.get("folder_id") != folder_id:
        raise RentalImportError("verified Drive mapping does not match the supplied folder URL")
    if not _is_rental(dev.get("status")):
        db.update_development_fields(dev["slug"], {"status": "Rental"})
        dev = db.get_development(dev["slug"]) or dev

    ingest = _ingest_and_extract(dev, mapping, rental=True)
    dev = db.get_development(dev["slug"]) or dev
    payload = catalog.build_payload(dev, include_published=False)
    documents = db.get_documents(dev["slug"])
    original_property_type = dev.get("property_type")
    original_zone = dev.get("zone")
    payload, rental_price = build_rental_payload(dev, payload, documents)
    updates = {}
    if dev.get("property_type") and not original_property_type:
        updates["property_type"] = dev["property_type"]
    if dev.get("zone") and not original_zone:
        updates["zone"] = dev["zone"]
    if updates:
        db.update_development_fields(dev["slug"], updates)

    generated = wix_content.get_or_generate(dev, payload)
    wix_result = wix_service.sync_development(
        dev["slug"], confirmation=wix_service.confirmation_token(dev["slug"]),
        payload_override=payload, generated_content_override=generated,
    )
    return {
        "status": "succeeded",
        "drive_folder_url": canonical_url,
        "development": {"slug": dev["slug"], "name": dev["name"], "status": "Rental"},
        "monthly_rent": {
            "amount": rental_price["amount"], "currency": rental_price["currency"],
            "amount_max": rental_price.get("amount_max"),
            "period": "month", "period_basis": rental_price["period_basis"],
            "source_document": rental_price["source_document"],
            "source_quote": rental_price["source_quote"],
        },
        "google_maps": ({
            "url": map_location["url"],
            "latitude": map_location["latitude"],
            "longitude": map_location["longitude"],
        } if map_location else None),
        "ingest": ingest,
        "wix": wix_result,
        "casamigo_listing_created": False,
        "webflow_listing_created": False,
    }


def main() -> int:
    parser = argparse.ArgumentParser(description="Create a Wix rental listing from a Drive folder")
    parser.add_argument("drive_url", help="Google Drive folder URL (the only required input)")
    parser.add_argument(
        "--google-maps-url",
        help="Optional Google Maps place/short URL to save the verified listing pin",
    )
    args = parser.parse_args()
    logging.basicConfig(level=logging.INFO, format="%(asctime)s - %(levelname)s - %(message)s")
    try:
        db.init_db()
        result = create_rental_listing(args.drive_url, google_maps_url=args.google_maps_url)
        print(json.dumps(result, ensure_ascii=False, indent=2))
        return 0
    except Exception as exc:
        log.error("Rental listing was not synced (%s): %s", exc.__class__.__name__, exc)
        return 1


if __name__ == "__main__":
    raise SystemExit(main())
