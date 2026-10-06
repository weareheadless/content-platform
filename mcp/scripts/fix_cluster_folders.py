# -*- coding: utf-8 -*-
"""
Fix shared-folder clusters: re-point each development to its real sub-folder.

The BaseTotal source assigns the SAME parent folder (developer or city root) to
many development rows. Each parent contains per-development subfolders (often
Developer/City/Development). This script:

  1. For each cluster (parent folder shared by 2+ devs), walks the subfolder
     tree and matches each dev to its real folder by name.
  2. Updates each matched dev's drive_folder_id / drive_url to that folder.
  3. Re-crawls the re-pointed dev so it pulls only its OWN docs.
  4. Outputs the unmatched devs (no folder found) as a review list.

Confirmed mappings are applied automatically. Ambiguous ones (e.g. 'akua'
matching 'AKUA SIGNATURE' vs plain 'AKUA') are output for review unless
overridden via --override.

Usage:
  python scripts/fix_cluster_folders.py --dry-run          # show the plan
  python scripts/fix_cluster_folders.py                    # apply + re-crawl
  python scripts/fix_cluster_folders.py --dev akua          # one dev
  python scripts/fix_cluster_folders.py --override akua=1ucmZInqXoNgqcon-c-9A1c4mmY5hnqaR
"""
import argparse
import json
import logging
import re
import sys
import time
from collections import defaultdict
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))
sys.path.insert(0, str(Path(__file__).resolve().parent))

from dotenv import load_dotenv  # noqa: E402
load_dotenv("/MCP/.env")
load_dotenv("/REAIupdate/.env", override=True)

from mcp_server import config, db, drive  # noqa: E402
import crawl_basetotal_pdfs as crawl  # noqa: E402
from crawl_basetotal_pdfs import process_development  # noqa: E402

config.ensure_dirs()
db.init_db()

logging.basicConfig(level=logging.INFO, format="%(asctime)s - %(levelname)s - %(message)s")
log = logging.getLogger("fix_cluster_folders")


def norm(s: str | None) -> str:
    return re.sub(r"[^a-z0-9]+", "", (s or "").lower())


CACHE_PATH = Path("/MCP/data/cluster_folder_walk_cache.json")


def _load_cache() -> dict:
    try:
        return json.loads(CACHE_PATH.read_text())
    except Exception:
        return {}


def _save_cache(cache: dict) -> None:
    CACHE_PATH.write_text(json.dumps(cache))


def walk_folders(folder_id: str, max_depth: int = 4, max_nodes: int = 400) -> list[dict]:
    cache = _load_cache()
    key = f"{folder_id}|{max_depth}|{max_nodes}"
    if key in cache:
        return cache[key]

    out = []

    def _walk(fid: str, path: str, depth: int):
        if len(out) >= max_nodes:
            return
        try:
            subs = drive.list_direct_subfolders(fid)
        except Exception as e:
            log.warning(f"  walk failed at {path}: {e}")
            return
        for s in subs:
            if len(out) >= max_nodes:
                return
            p = f'{path}/{s["name"]}' if path else s['name']
            out.append({"id": s["id"], "name": s["name"], "path": p, "depth": depth})
            if depth < max_depth:
                _walk(s["id"], p, depth + 1)

    _walk(folder_id, "", 0)

    cache[key] = out
    _save_cache(cache)
    return out


# Subfolder names that indicate a CONTENT sub-folder, not the development's
# own root (e.g. 'Material para brokers', 'DRON VIDEOS', 'RENTAS', 'BROKERS',
# 'Marketing'). These shouldn't be picked as the dev's folder.
_CONTENT_HINT = re.compile(
    r"material|dron|drone|broker|rentas?|marketing|promo|formatos|cuentas|"
    r"legales|avance|manual|template|chepinas|planos|inventario|videos",
    re.IGNORECASE,
)


def match_dev(dev: dict, nodes: list[dict]) -> tuple[dict | None, int]:
    """Find the best folder node for a dev. Returns (node, score)."""
    dn = norm(dev.get("name"))
    best, best_score = None, 0
    for n in nodes:
        # Skip content sub-folders that aren't the dev's own root.
        if _CONTENT_HINT.search(n["name"] or ""):
            continue
        sn = norm(n["name"])
        score = 0
        if dn and sn == dn:
            score = 3
        elif dn and (dn in sn or sn in dn):
            score = 2
        else:
            dt = set(dn.split()) if dn else set()
            st = set(sn.split()) if sn else set()
            score = len(dt & st)
        if score > best_score or (score == best_score and score > 0
                                  and best is not None and n["depth"] < best[1]):
            best = (n, n["depth"])
            best_score = score
    return (best[0] if best else None, best_score)


# ── Hard overrides for ambiguous matches discovered during the scan ──────
# dev_slug -> folder_id (the correct folder when fuzzy matching is wrong).
OVERRIDES = {
    # 'akua' fuzzy-matched 'AKUA SIGNATURE'; plain AKUA is the right one.
    "akua": "1ucmZInqXoNgqcon-c-9A1c4mmY5hnqaR",
    "akua-reserve": "1ioOK6RjMrwPD0mJRPVRjkDW6g79iBx0h",
}


def build_plan(dev_slug: str | None = None) -> list[dict]:
    by_folder = defaultdict(list)
    for d in db.list_developments(limit=100000):
        if d.get("drive_folder_id"):
            by_folder[d["drive_folder_id"]].append(d)
    clusters = {f: ds for f, ds in by_folder.items() if len(ds) > 1}

    plan = []  # {dev, action, folder_id, path, reason}
    for fid, devs in sorted(clusters.items(), key=lambda x: -len(x[1])):
        if dev_slug and not any(d["slug"] == dev_slug for d in devs):
            continue
        nodes = walk_folders(fid)
        for d in sorted(devs, key=lambda x: x["slug"]):
            if dev_slug and d["slug"] != dev_slug:
                continue
            override = OVERRIDES.get(d["slug"])
            if override:
                node = next((n for n in nodes if n["id"] == override), None)
                if node is None:
                    # Override id may not be in the (possibly truncated) walk —
                    # construct a synthetic node so the re-point still applies.
                    name = drive.get_folder_name(override) or "override"
                    node = {"id": override, "name": name,
                            "path": f"/{name}", "depth": 0}
                plan.append({"dev": d, "action": "repoint",
                             "folder_id": node["id"], "path": node["path"],
                             "reason": "override"})
                continue
            node, score = match_dev(d, nodes)
            if node and score >= 2:
                plan.append({"dev": d, "action": "repoint",
                             "folder_id": node["id"], "path": node["path"],
                             "reason": f"score={score}"})
            else:
                plan.append({"dev": d, "action": "no-match", "folder_id": None,
                             "path": None, "reason": "no folder matches"})
    return plan


def main() -> None:
    parser = argparse.ArgumentParser(description="Re-point clustered devs to their real folder")
    parser.add_argument("--dry-run", action="store_true", help="Show plan, no writes")
    parser.add_argument("--dev", type=str, default=None, help="Single dev slug")
    parser.add_argument("--skip-crawl", action="store_true", help="Re-point but don't re-crawl")
    parser.add_argument("--override", action="append", default=[],
                        help="dev_slug=folder_id to force a mapping")
    args = parser.parse_args()

    for o in args.override:
        if "=" in o:
            k, v = o.split("=", 1)
            OVERRIDES[k.strip()] = v.strip()

    plan = build_plan(args.dev)

    repoints = [p for p in plan if p["action"] == "repoint"]
    nomatch = [p for p in plan if p["action"] == "no-match"]

    # A prior run may have committed the folder update before being
    # interrupted during its crawl. Allow an explicit dev resume in that
    # state, even though it is no longer part of a shared-folder cluster.
    if args.dev and not args.dry_run and not repoints and not nomatch:
        d = db.get_development(args.dev)
        if not d or not d.get("drive_folder_id"):
            log.error(f"[{args.dev}] cannot resume: development or Drive folder missing")
            return
        for old in db.get_documents(args.dev):
            db.remove_document(args.dev, old["drive_file_id"])
        res = process_development(d)
        log.info(f"[{args.dev}] re-crawl: {res.get('files', 0)} files")
        return

    print(f"=== CLUSTER FIX PLAN ({'DRY-RUN' if args.dry_run else 'APPLY'}) ===")
    print(f"re-point: {len(repoints)} | no-match: {len(nomatch)}\n")

    print("--- REPOINT ---")
    for p in repoints:
        d = p["dev"]
        print(f'  {d["slug"]:24} -> {p["path"]} [{p["folder_id"]}] ({p["reason"]})')

    if args.dry_run:
        print("\n--- NO-MATCH (needs review) ---")
        for p in nomatch:
            d = p["dev"]
            print(f'  {d["slug"]:24} ({d["name"]})')
        print("\n(dry-run — nothing applied)")
        return

    # ── Apply re-pointings ───────────────────────────────────────────────
    applied = 0
    for p in repoints:
        d = p["dev"]
        try:
            new_url = f"https://drive.google.com/drive/folders/{p['folder_id']}"
            db.update_development_drive(d["slug"], new_url, p["folder_id"])
            log.info(f"[{d['slug']}] re-pointed -> {p['path']}")
            applied += 1
            if not args.skip_crawl:
                # Clear old docs so the crawl doesn't keep sibling content.
                for old in db.get_documents(d["slug"]):
                    db.remove_document(d["slug"], old["drive_file_id"])
                res = process_development(db.get_development(d["slug"]) or d)
                log.info(f"[{d['slug']}] re-crawl: {res.get('files', 0)} files")
                time.sleep(1)
        except Exception as e:
            log.error(f"[{d['slug']}] FAILED: {e}")

    print(f"\nApplied {applied}/{len(repoints)} re-pointings.")

    print("\n--- NO-MATCH (needs review) ---")
    for p in nomatch:
        d = p["dev"]
        print(f'  {d["slug"]:24} ({d["name"]})')

    # Save the review list for the record.
    out = [{"slug": p["dev"]["slug"], "name": p["dev"]["name"],
            "action": p["action"]} for p in plan]
    Path("/MCP/data/cluster_fix_review.json").write_text(
        json.dumps(out, indent=1, ensure_ascii=False))


if __name__ == "__main__":
    main()
