"""Read-only catalog coverage; --publish-evidence writes sanitized origin records."""
import argparse
import csv
import hashlib
import json
import sqlite3
import sys
from collections import Counter
from pathlib import Path

from PIL import Image

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
from mcp_server import config, db, drip_evidence, atlas_media


def candidate_audit(conn, slug, publish):
    reasons = set()
    seen = set()
    counts = Counter()
    scores = {"showroom": 50, "render": 50, "interior": 30, "exterior": 15,
              "amenity": 15, "construction": 10, "floor_plan": 5}
    best = 0
    basis = ""
    for source in drip_evidence.reviewed_rows(conn, slug):
        row = dict(source)
        counts["images"] += 1
        if not row["review"]:
            counts["pending_bilingual"] += 1
        category = row["caption_category"]
        if not category:
            reasons.add("unclassified")
        if not row["is_real_estate"] or category not in scores:
            continue
        if row["fresh_tag"] == "construction":
            category = "construction"
        try:
            ref = drip_evidence.evidence(row)
        except ValueError as exc:
            reasons.add(str(exc))
            continue
        path = Path(row["local_path"] or "")
        if not path.is_file() or not path.resolve().is_relative_to(config.STORAGE_DIR.resolve()):
            reasons.add("missing_bytes")
            continue
        raw = path.read_bytes()
        digest = hashlib.sha256(raw).hexdigest()
        if digest in seen:
            continue
        if row["sha256"] and digest != row["sha256"]:
            reasons.add("changed_bytes")
            continue
        stable = hashlib.sha1(row["local_path"].encode()).hexdigest()[:10]
        targets = [config.WIRE_IMAGE_DIR / f"{slug}-{stable}{path.suffix}"]
        if row["origin_url"]:
            targets.insert(0, config.WIRE_IMAGE_DIR / row["origin_url"].rsplit("/", 1)[1])
        if not any(p.is_file() and p.read_bytes() == raw for p in targets):
            reasons.add("missing_exact_origin")
            continue
        try:
            with Image.open(path) as image:
                if image.format not in {"JPEG", "PNG", "WEBP"}:
                    raise ValueError
        except (OSError, ValueError, Image.DecompressionBombError):
            reasons.add("invalid_image")
            continue
        ref["sha256"] = digest
        if publish:
            drip_evidence.publish_reference(ref)
        seen.add(digest)
        if category in {"construction", "floor_plan"}:
            counts[category] += 1
        else:
            counts["gallery"] += 1
        if category in {"showroom", "render", "exterior"} and scores[category] > best:
            best = scores[category]
            basis = ref["captured_at_basis"]
    if not counts["images"]:
        reasons.add("no_image_documents")
    if not best:
        reasons.add("no_eligible_cover")
    if counts["pending_bilingual"]:
        reasons.add("bilingual_review_pending")
    return [int(bool(best)), basis, counts["gallery"], counts["construction"],
            counts["floor_plan"], counts["images"], counts["pending_bilingual"]], reasons


def audit(conn, slug, publish, verify_http=False):
    rows, missing = drip_evidence.manifest_rows(conn, slug, publish=publish)
    gaps = set(missing)
    verified = []
    for row in rows:
        path = config.WIRE_IMAGE_DIR / row["url"].rsplit("/", 1)[1]
        if not path.is_file() or hashlib.sha256(path.read_bytes()).hexdigest() != row["sha256"]:
            gaps.add("missing_exact_origin")
            continue
        if verify_http:
            from mcp_server.drip_preview import verify_origin
            import requests
            try:
                verify_origin(row)
            except (ValueError, requests.RequestException):
                gaps.add("http_verification_failed")
                continue
        verified.append(row)
    manifest = atlas_media.build_media(verified)
    media = manifest["media"]
    index = manifest["cover_index"]
    images, pending = conn.execute("""SELECT count(*),count(*)-count(s.document_id)
        FROM documents d LEFT JOIN drip_image_sources s
        ON s.document_id=d.id AND s.source_md5 IS d.md5
        WHERE d.dev_slug=? AND d.mime_type LIKE 'image/%'""", (slug,)).fetchone()
    if not images:
        gaps.add("no_image_documents")
    if index is None:
        gaps.add("no_eligible_cover")
    return [int(index is not None), media[index]["captured_at_basis"] if index is not None else "",
            sum(m["kind"] == "property" for m in media), len(manifest["constructionUpdates"]),
            sum(m["kind"] == "floor_plan" for m in media), images, pending], gaps


def main():
    parser = argparse.ArgumentParser()
    parser.add_argument("--seed", type=Path, required=True)
    parser.add_argument("--publish-evidence", action="store_true")
    parser.add_argument("--verify-http", action="store_true")
    parser.add_argument("--presence", type=Path)
    parser.add_argument("--out", type=Path, required=True)
    args = parser.parse_args()
    if db._running_under_tests():
        raise RuntimeError("Not a test command")
    seed = json.loads(args.seed.read_text())
    tulum = {r["data"]["source_id"] for r in seed["collections"]["listings"]
             if r["locale"] == "en" and r["data"]["town_slug"] == "tulum"}
    presence = {}
    if args.presence:
        with args.presence.open() as f:
            presence = {r["slug"]: r for r in csv.DictReader(f)}
    conn = sqlite3.connect(f"file:{config.CATALOG_DB}?mode=ro", uri=True)
    conn.row_factory = sqlite3.Row
    slugs = {r[0] for r in conn.execute("SELECT slug FROM developments")}
    if tulum - slugs:
        raise ValueError("Missing Atlas source identities")
    totals = Counter()
    with args.out.open("w") as out:
        writer = csv.writer(out)
        writer.writerow(["slug", "atlas_tulum", "cover", "captured_at_basis", "gallery",
                         "construction", "floor_plan", "images", "pending_bilingual",
                         "photo_gaps", "missing_at_presence_baseline"])
        for slug in sorted(slugs, key=lambda s: (s not in tulum, s)):
            values, gaps = audit(conn, slug, args.publish_evidence, args.verify_http)
            absent = [k for k, v in presence.get(slug, {}).items()
                      if v == "False" and k != "five_images_flagged_real_estate"]
            writer.writerow([slug, int(slug in tulum), *values, ";".join(sorted(gaps)),
                             ";".join(absent) if slug in presence else "not_audited"])
            totals["listings"] += 1
            totals["cover"] += values[0]
            totals["tulum"] += int(slug in tulum)
            totals["tulum_cover"] += int(slug in tulum) * values[0]
            totals["awaitingPhotos"] += 1 - values[0]
            totals["tulum_awaitingPhotos"] += int(slug in tulum) * (1 - values[0])
            if values[0]:
                if slug in tulum:
                    totals["tulum_" + values[1]] += 1
                    totals["tulum_developer_shared"] += 1
                totals[values[1]] += 1
                totals["developer_shared"] += 1
    print(dict(totals))


if __name__ == "__main__":
    main()
