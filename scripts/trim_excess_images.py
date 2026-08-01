# -*- coding: utf-8 -*-
"""
Cleanup — trim excess gallery images per development.

The initial crawl (before the MAX_IMAGES_PER_DEV cap) downloaded thousands of
raw photos from large Drive folders (adhonai: 1222, aflora: 411, ...). This
script trims each development's images down to MAX_IMAGES_PER_DEV, deleting
the excess files from disk and removing their rows from the catalog.

Usage:
  python scripts/trim_excess_images.py [--dry-run]
"""
import argparse
import logging
import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

from mcp_server import config, db  # noqa: E402

logging.basicConfig(
    level=getattr(logging, config.LOG_LEVEL, logging.INFO),
    format="%(asctime)s - %(levelname)s - %(name)s - %(message)s",
)
log = logging.getLogger("trim")


def trim_dev_images(dev_slug: str, cap: int, dry_run: bool = False) -> int:
    """Trim a development's images down to `cap`. Returns files deleted."""
    conn = db.get_conn()
    rows = conn.execute(
        """SELECT id, local_path FROM documents
           WHERE dev_slug = ? AND mime_type LIKE 'image/%'
           ORDER BY id""",
        (dev_slug,),
    ).fetchall()

    if len(rows) <= cap:
        return 0

    deleted = 0
    for row in rows[cap:]:  # keep the first `cap`, delete the rest
        local_path = row["local_path"]
        if local_path:
            p = Path(local_path)
            if p.exists():
                if not dry_run:
                    p.unlink()
                deleted += 1
        if not dry_run:
            conn.execute("DELETE FROM documents WHERE id = ?", (row["id"],))
    if not dry_run:
        conn.commit()
    return deleted


def main():
    parser = argparse.ArgumentParser(description="Trim excess gallery images per development")
    parser.add_argument("--dry-run", action="store_true", help="Show what would be deleted without deleting")
    parser.add_argument("--cap", type=int, default=config.MAX_IMAGES_PER_DEV,
                        help="Max images to keep per development")
    args = parser.parse_args()

    config.ensure_dirs()
    db.init_db()

    conn = db.get_conn()
    devs = conn.execute(
        """SELECT dev_slug, COUNT(*) c FROM documents
           WHERE mime_type LIKE 'image/%' GROUP BY dev_slug HAVING c > ?""",
        (args.cap,),
    ).fetchall()

    total_deleted = 0
    for dev in devs:
        n = trim_dev_images(dev["dev_slug"], args.cap, args.dry_run)
        total_deleted += n
        log.info(f"[{dev['dev_slug']}] {dev['c']} images -> keep {args.cap}, "
                 f"delete {n}{' (dry-run)' if args.dry_run else ''}")

    log.info(f"Total images to delete: {total_deleted}{' (dry-run)' if args.dry_run else ''}")


if __name__ == "__main__":
    main()
