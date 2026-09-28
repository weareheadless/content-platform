# -*- coding: utf-8 -*-
"""
Ingest the per-development document links from /REAIupdate/dev_data/*.json
into the MCP catalog.

The seeder (mcp_server/seeds.py) uses dev_data only for METADATA; the
doc_links it parses (price_list_url, brochure_url, ...) were never
downloaded. This script closes that gap for the field that matters most:

    price_list_url  ->  storage/{slug}/docs/price_list/{file_id}.pdf
                        + documents row (doc_type='price_list')

Skips devs that already have a price list with a local file, or whose exact
drive_file_id is already catalogued. Safe to re-run.

Usage:
  python scripts/ingest_dev_data_docs.py --dry-run
  python scripts/ingest_dev_data_docs.py                 # all missing
  python scripts/ingest_dev_data_docs.py --dev b-savage  # one dev
"""
import argparse
import hashlib
import json
import logging
import sys
import time
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

from dotenv import load_dotenv

load_dotenv("/MCP/.env")

logging.basicConfig(level=logging.INFO,
                    format="%(asctime)s - %(levelname)s - %(message)s")
log = logging.getLogger("ingest_dev_data_docs")

DEV_DATA_DIR = Path("/REAIupdate/dev_data")
DOC_KEY = "price_list_url"
DOC_TYPE = "price_list"


def main() -> None:
    parser = argparse.ArgumentParser(description=__doc__.splitlines()[1])
    parser.add_argument("--dry-run", action="store_true")
    parser.add_argument("--dev", action="append", default=[],
                        help="Limit to dev slug(s); repeatable")
    args = parser.parse_args()

    from mcp_server import config, db, drive  # noqa: E402
    config.ensure_dirs()
    db.init_db()

    wanted = set(args.dev) or None
    stats = {"ingested": 0, "skipped_have_plist": 0, "skipped_known_file": 0,
             "no_link": 0, "download_failed": 0}

    for path in sorted(DEV_DATA_DIR.glob("*.json")):
        try:
            data = json.loads(path.read_text(encoding="utf-8"))
        except Exception:
            continue
        name = data.get("development_name")
        url = data.get(DOC_KEY) or ""
        if not name or "drive.google.com" not in url:
            stats["no_link"] += 1
            continue
        file_id = drive.extract_file_id(url)
        if not file_id:
            stats["no_link"] += 1
            continue
        slug = db.slugify(name)
        if wanted and slug not in wanted:
            continue

        # Already has a price list with a local file? Nothing to do.
        existing_plists = [d for d in db.get_documents(slug)
                           if d.get("doc_type") == DOC_TYPE and d.get("local_path")]
        if existing_plists:
            stats["skipped_have_plist"] += 1
            continue
        if db.get_document_by_drive_id(slug, file_id):
            stats["skipped_known_file"] += 1
            continue

        dest = config.STORAGE_DIR / slug / "docs" / DOC_TYPE / f"{file_id}.pdf"
        if args.dry_run:
            log.info(f"[dry-run] would ingest {slug} <- {url[:70]}")
            stats["ingested"] += 1
            continue

        # Drive API first (handles permissions + Workspace exports),
        # public URL as fallback inside download_file.
        result = None
        try:
            svc_meta = {"id": file_id, "mimeType": "application/pdf"}
            result = drive.download_file(svc_meta, dest)
        except Exception as e:
            log.warning(f"{slug}: API download error: {e}")
        if not result:
            result = drive.download_public(file_id, dest)
        if not result or not result.exists() or result.stat().st_size < 1024:
            log.warning(f"{slug}: download failed ({url[:60]}…)")
            stats["download_failed"] += 1
            continue
        blob = result.read_bytes()
        db.upsert_document({
            "dev_slug": slug,
            "drive_file_id": file_id,
            "drive_name": f"{name} - price list (dev_data)",
            "drive_path": None,
            "doc_type": DOC_TYPE,
            "mime_type": "application/pdf",
            "size_bytes": len(blob),
            "md5": hashlib.md5(blob).hexdigest(),
            "modified_time": time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime()),
            "local_path": str(result),
            "text_path": None,
            "text_chars": None,
            "ocr_engine": None,
            "extracted_at": time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime()),
        })
        stats["ingested"] += 1
        log.info(f"ingested {slug}: {result.name} ({len(blob)//1024} KB)")

    log.info(f"Done{'' if not args.dry_run else ' (DRY-RUN)'}: {stats}")


if __name__ == "__main__":
    main()
