# -*- coding: utf-8 -*-
"""Probe remaining crawl targets' Drive folders to find devs with actual files.

Lists each folder (cheap, no download) and reports which have relevant files,
so we can crawl only the devs that actually have source material instead of
wasting time on empty folders.
"""
import sys
import time
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

from mcp_server import config, db, drive  # noqa: E402

config.ensure_dirs()
db.init_db()

targets = db.list_crawl_targets(limit=100000)
print(f"Probing {len(targets)} remaining crawl targets...", flush=True)

with_files = []
empty = []
errors = []
for i, t in enumerate(targets):
    slug = t["slug"]
    folder_id = t.get("drive_folder_id")
    if not folder_id:
        empty.append((slug, t["name"], "no folder"))
        continue
    snapshot = drive.list_folder_snapshot(folder_id)
    if snapshot.status != "complete":
        errors.append((slug, t["name"], snapshot.error or snapshot.status))
        print(f"  [ERR] {t['name']:<30} ({slug}) — {snapshot.status}", flush=True)
    elif snapshot.files:
        with_files.append((slug, t["name"], len(snapshot.files)))
        print(f"  [HIT] {t['name']:<30} ({slug}) — {len(snapshot.files)} files", flush=True)
    else:
        empty.append((slug, t["name"], "0 files"))
    time.sleep(0.3)  # rate-limit politeness

print(f"\n=== SUMMARY ===")
print(f"Probed: {len(targets)}")
print(f"  WITH files: {len(with_files)}")
print(f"  Empty:      {len(empty)}")
print(f"  Errors:     {len(errors)}")
print(f"\nFirst 20 devs WITH files:")
for slug, name, n in with_files[:20]:
    print(f"  {name:<30} ({slug}) — {n} files")
