# -*- coding: utf-8 -*-
"""
Cleanup — trim each development's documents to the per-dev download budget.

The initial crawl (before the MAX_FILES_PER_DEV budget) downloaded far too
many files from large Drive folders (adhonai: 110, acacia: 71, ...). This
script trims each development down to the budget, keeping the priority
documents (brochure, price list, availability, financing) + a bounded gallery
+ a few "other" docs, and deleting the excess files from disk + catalog.

Uses the same selection logic as the crawler (classifier.select_files_for_download)
so the kept set matches what a fresh crawl would produce.

Usage:
  python scripts/trim_excess_documents.py [--dry-run]
"""
import argparse
import logging
import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

from mcp_server import config, db, classifier  # noqa: E402

logging.basicConfig(
    level=getattr(logging, config.LOG_LEVEL, logging.INFO),
    format="%(asctime)s - %(levelname)s - %(name)s - %(message)s",
)
log = logging.getLogger("trim")


def trim_dev(dev_slug: str, dry_run: bool = False) -> int:
    """Trim a development's documents to the budget. Returns files deleted."""
    conn = db.get_conn()
    rows = conn.execute(
        "SELECT * FROM documents WHERE dev_slug = ?", (dev_slug,)
    ).fetchall()
    if not rows:
        return 0

    # Rebuild file dicts in the shape select_files_for_download expects.
    files = []
    for r in rows:
        files.append({
            "id": r["drive_file_id"],
            "name": r["drive_name"],
            "mimeType": r["mime_type"],
            "doc_type": r["doc_type"],
        })

    keep = classifier.select_files_for_download(
        files,
        max_files=config.MAX_FILES_PER_DEV,
        max_images=config.MAX_IMAGES_PER_DEV,
        max_other=config.MAX_OTHER_DOCS_PER_DEV,
        max_per_type=config.MAX_DOCS_PER_TYPE,
    )
    keep_ids = {f["id"] for f in keep}

    deleted = 0
    for r in rows:
        if r["drive_file_id"] in keep_ids:
            continue
        local_path = r["local_path"]
        if local_path:
            p = Path(local_path)
            if p.exists():
                if not dry_run:
                    p.unlink()
                deleted += 1
        if not dry_run:
            conn.execute("DELETE FROM documents WHERE id = ?", (r["id"],))
    if not dry_run:
        conn.commit()
    return deleted


def main():
    parser = argparse.ArgumentParser(description="Trim each development's documents to the per-dev budget")
    parser.add_argument("--dry-run", action="store_true", help="Show what would be deleted without deleting")
    args = parser.parse_args()

    config.ensure_dirs()
    db.init_db()

    conn = db.get_conn()
    devs = conn.execute(
        "SELECT DISTINCT dev_slug FROM documents"
    ).fetchall()

    total_deleted = 0
    for dev in devs:
        n = trim_dev(dev["dev_slug"], args.dry_run)
        total_deleted += n
        if n:
            log.info(f"[{dev['dev_slug']}] delete {n}{' (dry-run)' if args.dry_run else ''}")

    log.info(f"Total files to delete: {total_deleted}{' (dry-run)' if args.dry_run else ''}")


if __name__ == "__main__":
    main()
