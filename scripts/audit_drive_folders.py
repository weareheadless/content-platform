# -*- coding: utf-8 -*-
"""
Audit every development's Drive folder mapping and rediscover the real
folders when mappings are stale (the XKAA failure mode).

For each development this classifies the folder as:

    ok            folder reachable and has files
    no_folder     no drive_folder_id anchored
    dead_folder   Google returns 404 — folder deleted or not shared with us
    empty_folder  reachable but zero relevant files
    shared_parent reachable folder contains multiple project-like subfolders
    content_mismatch reachable folder has files but no project-data signal

For every non-ok dev WITHOUT a price list already, it then runs a Drive
name search for candidate folders whose name matches the dev's name, so a
human (or --apply) can re-anchor confidently.

By default, existing local price lists are treated as already crawled and are
not re-inspected. Pass --content to inspect those folders too. Content flags
are review signals only; --apply never re-anchors a shared parent or a content
mismatch automatically.

Results are cached in data/drive_audit.json (skip re-checks for 7 days).

Usage:
  python scripts/audit_drive_folders.py                 # audit + report
  python scripts/audit_drive_folders.py --apply         # fix unambiguous ones
  python scripts/audit_drive_folders.py --force         # ignore cache
  python scripts/audit_drive_folders.py --content       # inspect crawled folders too
  python scripts/audit_drive_folders.py --dev xkaa-2    # one dev
"""
import argparse
import json
import logging
import re
import sys
import time
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

from dotenv import load_dotenv

load_dotenv("/MCP/.env")

import os  # noqa: E402

logging.basicConfig(level=logging.INFO,
                    format="%(asctime)s - %(levelname)s - %(message)s")
log = logging.getLogger("audit_drive_folders")

CACHE = Path(os.getenv("MCP_DATA_DIR", "/MCP/data")) / "drive_audit.json"
CACHE_TTL = 7 * 86400
CACHE_VERSION = 2
CITY_WORDS = {"tulum", "playa", "del", "carmen", "cancun", "puerto", "morelos",
              "aventuras", "bacalar", "cozumel", "holbox", "mahahual", "soliman",
              "tankah", "chemuyil", "akumal", "pdc", "mx", "entregado", "fase"}

# These are intentionally broad document-name signals. They are used to flag
# suspicious folders, never to decide that a folder is safe to ingest.
PROJECT_DATA_HINTS = {
    "brochure", "presentacion", "presentation", "preventa", "pressventa",
    "precio", "price", "lista", "list", "inventario", "inventory",
    "disponibilidad", "availability", "ficha", "spec", "plano", "plan",
    "render", "amenit", "proyecto", "project", "folleto", "deck",
}

# Folder names that usually organize a single project's documents rather than
# represent another project. This prevents ENGLISH/ESPAÑOL or BROCHURE folders
# from being mistaken for sibling developments.
CONTENT_FOLDER_HINTS = {
    "brochure", "precios", "price", "prices", "presentacion", "presentaciones",
    "presentation", "presentations", "planos", "renders", "render", "tipologias",
    "avance", "obra", "contratos", "ficha", "fact", "sheet", "showroom",
    "marketing", "formatos", "formats", "cuentas", "bancarias", "acabados",
    "finishings", "finishes", "master", "plan", "memoria", "descriptiva",
    "ventaneria", "carpinteria", "cv", "desarrollador", "developer", "roi",
    "inventario", "inventory", "disponibilidad", "availability", "esquema",
    "pagos", "payment", "chepinas", "fases", "fase", "fotos", "photos",
    "imagenes", "images", "galeria", "gallery", "videos", "video", "english",
    "espanol", "ingles", "spanish", "comprimidos", "compressed",
}


def _squash(s):
    return re.sub(r"[^a-z0-9]+", "", (s or "").lower())


def _core_tokens(s):
    return {t for t in re.split(r"[^a-z0-9]+", (s or "").lower()) if t} - CITY_WORDS


def _tokens(s):
    return {t for t in re.split(r"[^a-z0-9]+", (s or "").lower()) if t}


def _name_match_score(expected, actual):
    """Return a conservative score for a known project name in a folder name."""
    expected_sq = _squash(expected)
    actual_sq = _squash(actual)
    if not expected_sq or not actual_sq:
        return 0
    if expected_sq == actual_sq:
        return 3
    # Avoid treating short names such as "Awa" as a match for arbitrary words.
    if len(expected_sq) >= 4 and expected_sq in actual_sq:
        return 3
    expected_core = _core_tokens(expected)
    actual_core = _core_tokens(actual)
    if expected_core and expected_core <= actual_core:
        return 2
    return 0


def _known_matches(name, known_devs):
    """Return known development rows whose names plausibly describe ``name``."""
    matches = []
    for dev in known_devs:
        score = max(
            _name_match_score(dev.get("name"), name),
            _name_match_score(str(dev.get("slug") or "").replace("-", " "), name),
        )
        if score:
            matches.append({"slug": dev.get("slug"), "name": dev.get("name"),
                            "score": score})
    return sorted(matches, key=lambda m: (-m["score"], -len(m.get("name") or "")))


def _known_file_projects(files, known_devs):
    """Find known project names explicitly present in file names or paths."""
    counts = {}
    samples = {}
    for file_meta in files:
        text = f"{file_meta.get('name', '')} {file_meta.get('path', '')}"
        for dev in known_devs:
            slug = dev.get("slug")
            if not slug or not (
                _contains_exact_name(dev.get("name"), text)
                or _contains_exact_name(str(slug).replace("-", " "), text)
            ):
                continue
            counts[slug] = counts.get(slug, 0) + 1
            samples.setdefault(slug, file_meta.get("name"))
    by_slug = {m["slug"]: m for m in known_devs if m.get("slug")}
    return [
        {"slug": slug, "name": by_slug.get(slug, {}).get("name"),
         "file_count": counts[slug], "sample": samples.get(slug)}
        for slug in sorted(counts, key=lambda s: (-counts[s], s))
    ]


def _contains_exact_name(expected, text):
    """Match normalized token sequences, not substrings inside words."""
    expected_tokens = _tokens(expected)
    actual_tokens = re.findall(r"[a-z0-9]+", (text or "").lower())
    if not expected_tokens or not actual_tokens:
        return False
    expected_sequence = re.findall(r"[a-z0-9]+", (expected or "").lower())
    target = "".join(expected_sequence)
    width = len(expected_sequence)
    return any("".join(actual_tokens[i:i + width]) == target
               for i in range(len(actual_tokens) - width + 1))


def _is_content_folder(name):
    words = {w for w in _tokens(name) if not w.isdigit()}
    if not words:
        return True
    # A folder with one or more content words and at most one qualifier is
    # normally a document bucket, e.g. "3. RENDERS comprimidos".
    content_words = words & CONTENT_FOLDER_HINTS
    return bool(content_words) and len(words - CONTENT_FOLDER_HINTS) <= 1


def _has_project_data_signal(file_meta):
    haystack = _squash(
        f"{file_meta.get('name', '')} {file_meta.get('path', '')}"
    )
    return any(hint in haystack for hint in PROJECT_DATA_HINTS)


def classify_folder_content(dev, files, subfolders, known_devs):
    """Classify an accessible folder from metadata without downloading files.

    This deliberately reports suspicious structure instead of selecting a new
    folder. A single database row can point at a city/developer container even
    when no other row currently shares that parent ID.
    """
    root_files = [f for f in files if "/" not in (f.get("path") or "").strip("/")]
    project_children = [s for s in subfolders if not _is_content_folder(s.get("name"))]
    child_matches = []
    for child in project_children:
        matches = _known_matches(child.get("name"), known_devs)
        if matches:
            best_score = matches[0]["score"]
            matches = [m for m in matches if m["score"] == best_score]
            child_matches.append({
                "id": child.get("id"),
                "name": child.get("name"),
                "matches": matches[:3],
            })

    project_files = [f for f in files if _has_project_data_signal(f)]
    known_file_projects = _known_file_projects(files, known_devs)
    expected_identity = next(
        (m for m in known_file_projects if m["slug"] == dev.get("slug")), None
    )
    other_known_projects = [m for m in known_file_projects
                            if m["slug"] != dev.get("slug")]

    content = {
        "relevant_file_count": len(files),
        "direct_file_count": len(root_files),
        "direct_subfolder_count": len(subfolders),
        "project_like_subfolder_count": len(project_children),
        "project_data_signal_count": len(project_files),
        "project_data_samples": [f.get("name") for f in project_files[:8]],
        "identity_signal_count": (expected_identity or {}).get("file_count", 0),
        "root_file_samples": [f.get("name") for f in root_files[:8]],
        "child_developments": child_matches,
        "other_known_projects": other_known_projects[:8],
    }

    # Two known project children are high-confidence evidence. Multiple
    # project-like children with almost no root files are a useful review signal
    # even when the projects are not in our catalog yet.
    if len(child_matches) >= 2 or (len(project_children) >= 2 and len(root_files) <= 3):
        content["state"] = "shared_parent"
        content["reason"] = (
            f"accessible folder contains {len(project_children)} project-like "
            f"subfolders and {len(root_files)} root files"
        )
    elif other_known_projects and not expected_identity:
        content["state"] = "content_mismatch"
        names = ", ".join(m.get("name") or m["slug"] for m in other_known_projects[:3])
        content["reason"] = f"file names point to other known projects: {names}"
    elif not project_files:
        content["state"] = "content_mismatch"
        content["reason"] = (
            f"accessible folder has {len(files)} relevant files but no "
            "brochure/price/availability/project-data filename signal"
        )
    else:
        content["state"] = "ok"
        content["reason"] = "project-data filename signals found"
    return content


def load_cache():
    try:
        return json.loads(CACHE.read_text())
    except Exception:
        return {}


def save_cache(c):
    CACHE.write_text(json.dumps(c, indent=1, sort_keys=True))


def main():
    ap = argparse.ArgumentParser(description=__doc__.splitlines()[1])
    ap.add_argument("--apply", action="store_true",
                    help="Re-anchor devs whose single equal-name candidate exists")
    ap.add_argument("--force", action="store_true", help="Ignore cache")
    ap.add_argument("--content", action="store_true",
                     help="Inspect folders even when a local price list exists")
    ap.add_argument("--dev", action="append", default=[])
    args = ap.parse_args()

    from mcp_server import config, db, drive  # noqa: E402
    config.ensure_dirs()
    db.init_db()
    service = drive.get_drive_service()

    wanted = set(args.dev) or None
    cache = load_cache()

    # ── classify ────────────────────────────────────────────────────────
    devs = db.list_developments(limit=100000)
    problems = []          # (slug, name, state, detail)
    known_devs = [{"slug": d.get("slug"), "name": d.get("name")} for d in devs]
    shared_folder_ids = {}
    for dev in devs:
        fid = dev.get("drive_folder_id")
        if fid:
            shared_folder_ids.setdefault(fid, []).append(dev.get("slug"))
    shared_folder_ids = {fid for fid, slugs in shared_folder_ids.items()
                         if len(slugs) > 1}
    stats = {"ok": 0, "no_folder": 0, "dead_folder": 0, "empty_folder": 0,
             "shared_parent": 0, "content_mismatch": 0, "has_plist": 0}

    def cached_entry(slug, fid):
        e = cache.get(slug)
        if (not args.force and e and e.get("version") == CACHE_VERSION
                and e.get("folder") == fid
                and time.time() - e.get("ts", 0) < CACHE_TTL):
            return e
        return None

    for dev in devs:
        slug = dev["slug"]
        if wanted and slug not in wanted:
            continue
        plists = [d for d in db.get_documents(slug)
                  if d.get("doc_type") == "price_list" and d.get("local_path")]
        fid = dev.get("drive_folder_id")
        state = None
        content = None
        if plists:
            stats["has_plist"] += 1
            if not args.content and fid not in shared_folder_ids:
                continue  # healthy for our purpose; skip deep checks
        if not fid:
            state = "no_folder"
            stats["no_folder"] += 1
        else:
            entry = cached_entry(slug, fid)
            if entry is not None:
                state = entry.get("state")
                content = entry.get("content")
            else:
                try:
                    folder_meta = service.files().get(fileId=fid, fields="id,name",
                                        supportsAllDrives=True).execute()
                    snapshot = drive.list_folder_snapshot(fid)
                    files = snapshot.files
                    subfolders = snapshot.subfolders
                    if snapshot.status != "complete":
                        state = ("dead_folder" if snapshot.status == "unreachable"
                                 else "error_folder")
                        content = {
                            "state": state,
                            "snapshot_status": snapshot.status,
                            "reason": snapshot.error or "incomplete Drive snapshot",
                        }
                        cache[slug] = {"version": CACHE_VERSION, "folder": fid,
                                       "state": state, "content": content, "ts": time.time()}
                        stats[state] = stats.get(state, 0) + 1
                        continue
                    content = classify_folder_content(dev, files, subfolders, known_devs)
                    state = (content["state"] if files or
                             content["state"] == "shared_parent" else "empty_folder")
                    content["folder_name"] = folder_meta.get("name")
                except Exception as e:
                    state = ("dead_folder" if "404" in str(e) else "error_folder")
                    content = {"reason": str(e)[:200]}
                cache[slug] = {"version": CACHE_VERSION, "folder": fid,
                               "state": state, "content": content, "ts": time.time()}
                time.sleep(getattr(config, "DRIVE_API_DELAY", 0.5))
            stats[state] = stats.get(state, 0) + 1
            if state == "ok":
                continue
        problems.append({"slug": slug, "name": dev.get("name"), "state": state,
                         "folder": fid or "", "content": content or {}})

    save_cache(cache)
    log.info(f"classification: {stats}")

    # ── name-search candidates for problem devs ─────────────────────────
    findings = []
    for problem in problems:
        slug = problem["slug"]
        name = problem["name"]
        state = problem["state"]
        fid = problem["folder"]
        toks = sorted(_core_tokens(name))
        if not toks:
            continue
        q = " and ".join(f"name contains '{t}'" for t in toks[:2]) + \
            " and mimeType='application/vnd.google-apps.folder' and trashed=false"
        cands = []
        try:
            tok = None
            while True:
                r = service.files().list(
                    q=q, fields="nextPageToken, files(id,name)",
                    supportsAllDrives=True, includeItemsFromAllDrives=True,
                    pageToken=tok).execute()
                cands += r["files"]
                tok = r.get("nextPageToken")
                if not tok:
                    break
        except Exception as e:
            log.warning(f"{slug}: name search failed: {str(e)[:80]}")
            cands = []
        target = _squash(name)
        scored = []
        for c in cands:
            csq = _squash(c["name"])
            if csq == target or (target in csq) or (csq in target):
                scored.append(c)
            elif toks and set(_core_tokens(c["name"])) >= set(toks):
                scored.append(c)
        scored = [c for c in scored if c["id"] != fid]
        findings.append({"slug": slug, "name": name, "state": state,
                         "current_folder": fid,
                         "content": problem["content"],
                         "candidates": [{"id": c["id"], "name": c["name"]}
                                        for c in scored[:5]]})
        time.sleep(getattr(config, "DRIVE_API_DELAY", 0.5))

    # ── report / apply ──────────────────────────────────────────────────
    exact = [f for f in findings
             if f["state"] in {"no_folder", "dead_folder", "error_folder", "empty_folder"}
             if len(f["candidates"]) == 1
             and _squash(f["candidates"][0]["name"]) == _squash(f["name"])]
    log.info(f"problem devs: {len(problems)} | with candidates: "
             f"{sum(1 for f in findings if f['candidates'])} | "
             f"single-exact-match: {len(exact)}")

    if args.apply:
        snap_path = config.BASETOTAL_SNAPSHOT
        try:
            snapshot = json.loads(Path(snap_path).read_text())
        except Exception:
            snapshot = None
        fixed = 0
        conn = db.get_conn()
        for f in exact:
            slug, new_id = f["slug"], f["candidates"][0]["id"]
            url = f"https://drive.google.com/drive/folders/{new_id}"
            conn.execute("UPDATE developments SET drive_url=?, drive_folder_id=? "
                         "WHERE slug=?", (url, new_id, slug))
            key = next((k for k in (snapshot or {}).get("developments", {})
                        if db.slugify(k) == slug), None)
            if snapshot is not None and key:
                snapshot["developments"][key]["drive_url"] = url
            fixed += 1
            log.info(f"re-anchored {slug} -> {new_id} ({f['candidates'][0]['name']})")
        if snapshot is not None:
            Path(snap_path).write_text(json.dumps(snapshot, ensure_ascii=False, indent=1))
        conn.commit()
        log.info(f"applied {fixed} re-anchors")

    out = {"generated": time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime()),
           "stats": stats, "findings": findings}
    Path(config.DATA_DIR / "drive_audit_report.json").write_text(
        json.dumps(out, indent=1, ensure_ascii=False))
    log.info(f"full report: {config.DATA_DIR}/drive_audit_report.json")


if __name__ == "__main__":
    main()
