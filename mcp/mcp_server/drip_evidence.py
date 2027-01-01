"""Resolve media evidence from current mapping and original observation only."""
import hashlib
import json
import os
import tempfile
from datetime import datetime, timezone

from . import config, db, drip_vision


def observation(row):
    for key, basis in (("captured_at", "camera"), ("modified_time", "source_modified"),
                       ("created_at", "first_seen")):
        try:
            value = datetime.fromisoformat((row.get(key) or "").replace("Z", "+00:00"))
        except ValueError:
            continue
        if value.tzinfo:
            return value.astimezone(timezone.utc).isoformat().replace("+00:00", "Z"), basis
    return None, None


def evidence(row):
    if not row.get("publicly_shareable") or not db.public_source(row):
        raise ValueError("not_shareable")
    if (row.get("mapping_state") != "verified" or not row.get("verified_at")
            or row.get("folder_kind") != "development_root"
            or not row.get("folder_id") or row.get("folder_id") != row.get("drive_folder_id")):
        raise ValueError("mapping_not_verified")
    stamp, basis = observation(row)
    if not stamp:
        raise ValueError("missing_observation")
    reviewed_at, _ = observation({"created_at": row["verified_at"]})
    if not reviewed_at:
        raise ValueError("invalid_mapping_review_time")
    return {
        "sha256": row["sha256"], "captured_at": stamp, "captured_at_basis": basis,
        "usage_provenance": {
            "basis": "developer_shared",
            "reviewed_mapping_ref": (f"developer-drive:{row['dev_slug']}:publicly_shareable:"
                                     f"reviewed-{row['verified_at'][:10]}"),
            "shareability": "publicly_shareable",
            "reviewed_at": reviewed_at,
        },
    }


def publish_reference(record):
    drip_vision.guard_processing()
    payload = json.dumps(record, sort_keys=True, separators=(",", ":")).encode()
    key = hashlib.sha256(payload).hexdigest()
    target = config.WIRE_IMAGE_DIR / f"evidence-{key}.json"
    if not target.exists():
        with tempfile.NamedTemporaryFile(dir=target.parent) as f:
            f.write(payload)
            f.flush()
            os.fchmod(f.fileno(), 0o644)
            try:
                os.link(f.name, target)
            except FileExistsError:
                pass
    if target.read_bytes() != payload:
        raise ValueError("evidence_mismatch")
    return f"{config.WIRE_IMAGE_BASE_URL}/{target.name}"


def reviewed_rows(conn, slug):
    rows = conn.execute("""SELECT d.*,m.mapping_state,m.folder_kind,m.verified_at,
        m.folder_id,v.drive_folder_id,s.captured_at,s.sha256,s.width,s.height,
        s.mime,s.public_url AS origin_url,r.review
        FROM documents d JOIN developments v ON v.slug=d.dev_slug
        LEFT JOIN development_drive_mappings m ON m.dev_slug=d.dev_slug AND m.is_current=1
        LEFT JOIN drip_image_sources s ON s.document_id=d.id AND s.source_md5 IS d.md5
        LEFT JOIN drip_image_reviews r ON r.sha256=s.sha256
        WHERE d.dev_slug=? AND d.mime_type LIKE 'image/%' ORDER BY d.id""", (slug,))
    return [row for row in rows if db.public_source(dict(row))]


def manifest_rows(conn, slug, *, publish=False):
    rows, missing = [], set()
    for source in reviewed_rows(conn, slug):
        row = dict(source)
        if not row["review"]:
            missing.add("vision_pending")
            continue
        review = json.loads(row["review"])
        if not review["is_real_estate"] or review["category"] in {"document", "other"}:
            continue
        try:
            ref = evidence(row)
        except ValueError as exc:
            missing.add(str(exc))
            continue
        if not row["origin_url"]:
            missing.add("origin_missing")
            continue
        if publish:
            page = publish_reference(ref)
        else:
            key = hashlib.sha256(json.dumps(ref, sort_keys=True, separators=(",", ":")).encode()).hexdigest()
            if not (config.WIRE_IMAGE_DIR / f"evidence-{key}.json").is_file():
                missing.add("evidence_pending")
                continue
            page = f"{config.WIRE_IMAGE_BASE_URL}/evidence-{key}.json"
        rows.append({**review, **ref, "source_page": page, "url": row["origin_url"],
                     "width": row["width"], "height": row["height"], "mime": row["mime"]})
    return rows, sorted(missing)
