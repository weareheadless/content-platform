# -*- coding: utf-8 -*-
"""
Document-relevance audit — find documents that DON'T belong to a development.

Corporate portfolios, developer brochures about OTHER projects, and sold-out /
misclassified files often get attached to the wrong development (e.g. Zonna's
"brochure" was actually Archipelago International's corporate portfolio, which
hallucinated a 'golf' amenity). A paid audit reserves every included source
and prevents subsequent automatic extraction charges for those bytes.

Per document it classifies:
  listing  — belongs to this development
  developer — builder background
  mismatch — corporate/portfolio/other-project/misclassified doc (doesn't belong)
  review   — uncertain, needs a human

Flags are written to `documents.relevance`. With --remove, mismatch docs are
deleted from the catalog (documents + extractions). After cleanup, run
`smart_re_extract.py` (or `crawl_basetotal_pdfs.py`) to re-extract the affected
developments from their remaining, correct documents.

Usage:
  python scripts/audit_document_relevance.py --dry-run            # preview scope only
  python scripts/audit_document_relevance.py --dev zonna --paid-audit
  python scripts/audit_document_relevance.py --remove             # delete mismatch docs
  python scripts/audit_document_relevance.py --dev zonna --remove
"""
import argparse
import json
import logging
import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

from dotenv import load_dotenv  # noqa: E402
load_dotenv("/MCP/.env")
load_dotenv("/REAIupdate/.env", override=True)

from mcp_server import config, db  # noqa: E402
from mcp_server import document_reads, extract_info, llm_chain  # noqa: E402

logging.basicConfig(level=logging.INFO, format="%(asctime)s - %(levelname)s - %(message)s")
log = logging.getLogger("audit_document_relevance")


def _llm_json(prompt: str, *, slug, docs) -> dict | None:
    def reserve():
        with document_reads.reservation_lock(config.DATA_DIR / "reports" / "susi-readings"), \
                document_reads._write() as conn:
            current = {d["drive_file_id"]: d for d in _audit_documents(slug)}
            for doc in docs:
                key = document_reads.key(doc)
                if (not key or current.get(doc["drive_file_id"]) != doc
                        or document_reads.known(conn, doc)):
                    raise llm_chain.LLMUnavailable("Document already requested or changed")
            conn.executemany(
                """INSERT INTO document_read_requests
                   (content_key,dev_slug,drive_file_id,requested_at) VALUES (?,?,?,?)""",
                [(key, slug, fid, db._now()) for key, fid in
                 {document_reads.key(d): d["drive_file_id"] for d in docs}.items()])

    try:
        content, _model = llm_chain.luna_text(
            [{"role": "user", "content": prompt}], purpose="document_relevance",
            dev_slug=slug, ref=docs[0]["drive_file_id"], before_send=reserve)
        return json.loads(content)
    except (llm_chain.LLMUnavailable, json.JSONDecodeError):
        return None


def _snippet(doc: dict, max_chars: int = 500) -> str:
    """Short text snippet from a document's extracted text (or '' for images)."""
    tp = doc.get("text_path")
    if not tp:
        return ""
    p = Path(tp)
    if not p.exists():
        return ""
    txt = extract_info.public_document_text(p.read_text(errors="ignore")).strip()
    return txt[:max_chars]


def _manifest(dev: dict, docs: list[dict]) -> str:
    lines = []
    for i, d in enumerate(docs):
        snippet = _snippet(d).replace("\n", " ").replace("|", " ")
        lines.append(f'{i}. name="{d.get("drive_name")}" type={d.get("doc_type")} '
                     f'mime={d.get("mime_type")} snippet="{snippet[:220]}"')
    return "\n".join(lines)


def _audit_documents(dev_slug: str) -> list[dict]:
    """Read public audit inputs together with the mapping identity to recheck."""
    conn = db.get_conn()
    rows = conn.execute(
        """SELECT d.*,
                  m.id AS _mapping_id, m.revision AS _mapping_revision,
                  m.folder_id AS _mapping_folder_id,
                  m.mapping_state AS _mapping_state,
                  s.mapping_revision AS _scan_mapping_revision,
                  s.pending_remap AS _pending_remap
             FROM documents d
             LEFT JOIN development_drive_mappings m
               ON m.dev_slug=d.dev_slug AND m.is_current=1
             LEFT JOIN drive_scan_state s ON s.dev_slug=d.dev_slug
            WHERE d.dev_slug=? AND d.publicly_shareable=1 AND s.pending_remap IS NULL
            ORDER BY d.doc_type, d.drive_name""",
        (dev_slug,),
    ).fetchall()
    return [dict(row) for row in rows]


def _write_verdicts(dev_slug: str, docs: list[dict],
                    verdicts: dict[int, str]) -> set[int]:
    """Write only verdicts whose prompt-time source and mapping are still current."""
    written = set()
    sql = """UPDATE documents
                SET relevance=?
              WHERE dev_slug=? AND drive_file_id=?
                AND md5 IS ? AND modified_time IS ? AND size_bytes IS ?
                AND drive_name IS ? AND mime_type IS ? AND text_path IS ?
                AND doc_type IS ? AND doc_type_override IS ? AND relevance IS ?
                AND COALESCE(publicly_shareable, 1)=1
                AND (SELECT id FROM development_drive_mappings
                      WHERE dev_slug=documents.dev_slug AND is_current=1) IS ?
                AND (SELECT revision FROM development_drive_mappings
                      WHERE dev_slug=documents.dev_slug AND is_current=1) IS ?
                AND (SELECT folder_id FROM development_drive_mappings
                      WHERE dev_slug=documents.dev_slug AND is_current=1) IS ?
                AND (SELECT mapping_state FROM development_drive_mappings
                      WHERE dev_slug=documents.dev_slug AND is_current=1) IS ?
                AND (SELECT mapping_revision FROM drive_scan_state
                      WHERE dev_slug=documents.dev_slug) IS ?
                AND (SELECT pending_remap FROM drive_scan_state
                      WHERE dev_slug=documents.dev_slug) IS NULL"""
    with db.transaction() as conn:
        for idx, doc in enumerate(docs):
            verdict = verdicts.get(idx)
            if verdict is None or doc.get("_pending_remap") is not None:
                continue
            cursor = conn.execute(
                sql,
                (verdict, dev_slug, doc["drive_file_id"], doc.get("md5"),
                 doc.get("modified_time"), doc.get("size_bytes"),
                 doc.get("drive_name"), doc.get("mime_type"), doc.get("text_path"),
                 doc.get("doc_type"), doc.get("doc_type_override"),
                 doc.get("relevance"), doc.get("_mapping_id"),
                 doc.get("_mapping_revision"), doc.get("_mapping_folder_id"),
                 doc.get("_mapping_state"), doc.get("_scan_mapping_revision")),
            )
            if cursor.rowcount:
                written.add(idx)
    return written


PROMPT = """You are auditing a real-estate catalog. Each development (project) has a Drive
folder. Classify each document into ONE of four roles:

- "listing"   -> about THIS development's product: its brochure, amenities,
                 price list, floor plans, photos, availability, financing,
                 renderings, specs. These describe the property itself.
- "developer" -> about the DEVELOPER / builder / company behind the project:
                 CV, resume, portfolio, company profile, corporate brand deck,
                 "About the developer", track record. These support developer
                 credibility (used in financial analysis) — they are valuable,
                 NOT junk, even though they don't describe the property.
- "mismatch"  -> about a DIFFERENT project (even same developer), a sold-out
                 archive of another dev, or pure junk (bank forms, client
                 registration, unrelated content). Does NOT belong here at all.
- "review"    -> cannot tell from the filename/snippet; needs human review.

DEVELOPMENT: {dev_name} ({dev_slug})
LOCATION: {location}

DOCUMENTS:
{manifest}

Return ONLY JSON: {{"docs": [{{"id": 0, "verdict": "listing", "reason": "..."}}, ...]}}
Verdict must be exactly one of listing|developer|mismatch|review.
- Prefer "listing" when the name/snippet is about THIS property.
- Prefer "developer" for CVs/portfolios/corporate decks — they belong for
  credibility even if they're about the developer rather than the property.
- Prefer "mismatch" ONLY when it's clearly ANOTHER project's material or junk.
- Use "review" when genuinely ambiguous. Be precise and conservative."""


def audit_dev(dev: dict, dry_run: bool = False, resume: bool = False) -> dict:
    slug = dev["slug"]
    # Do not expose private documents to the external model or write verdicts
    # for them. Missing legacy visibility flags remain public as elsewhere.
    docs = _audit_documents(slug)
    if not docs:
        return {"slug": slug, "docs": 0, "listing": 0, "developer": 0,
                "mismatch": 0, "review": 0, "skipped": []}
    # Cap the manifest so the LLM call stays cheap (images rarely matter).
    # Audit all non-image docs + a sample of images.
    non_images = [d for d in docs if not (d.get("mime_type") or "").startswith("image")]
    images = [d for d in docs if (d.get("mime_type") or "").startswith("image")]
    audited = non_images + images[:8]

    # Resume: re-audit only docs still needing a verdict. With the 4-category
    # model, a doc already judged listing/developer/review is settled; only
    # unset OR previously-"mismatch" docs get re-sent (to confirm or reclass).
    if resume:
        unresolved = [d for d in audited
                      if not d.get("relevance") or d.get("relevance") == "mismatch"]
        if not unresolved:
            counts = {"listing": 0, "developer": 0, "mismatch": 0, "review": 0}
            for d in audited:
                counts[d["relevance"]] = counts.get(d["relevance"], 0) + 1
            log.info(f"[{slug}] already audited — skipping (resume)")
            return {"slug": slug, "docs": len(audited), "listing": counts["listing"],
                    "developer": counts["developer"], "mismatch": counts["mismatch"],
                    "review": counts["review"], "skipped": [], "resumed": True}
        audited = unresolved

    if dry_run:
        log.info("[%s] %d public audit candidates; no model request", slug, len(audited))
        return {"slug": slug, "docs": len(audited), "listing": 0, "developer": 0,
                "mismatch": 0, "review": 0, "skipped": []}
    prompt = PROMPT.format(dev_name=dev.get("name") or slug, dev_slug=slug,
                           location=dev.get("location") or "",
                           manifest=_manifest(dev, audited))
    result = _llm_json(prompt, slug=slug, docs=audited)
    if result is None:
        log.warning(f"[{slug}] audit LLM call failed")
        return {"slug": slug, "docs": len(audited), "listing": 0, "developer": 0,
                "mismatch": 0, "review": 0, "skipped": []}

    verdicts = result.get("docs") if isinstance(result, dict) else None
    verdict_map = {}
    ambiguous = set()
    if isinstance(verdicts, list):
        for item in verdicts:
            if not isinstance(item, dict):
                continue
            idx = item.get("id")
            # JSON IDs must be actual integer indexes (not bools, strings or
            # coercible floats). Out-of-range IDs cannot identify a manifest
            # entry and are ignored.
            if type(idx) is not int or not 0 <= idx < len(audited):
                continue
            if idx in verdict_map or idx in ambiguous:
                verdict_map.pop(idx, None)
                ambiguous.add(idx)
                continue
            verdict = item.get("verdict")
            if not isinstance(verdict, str) or verdict not in {
                    "listing", "developer", "mismatch", "review"}:
                verdict = None
            verdict_map[idx] = verdict

    stats = {"slug": slug, "docs": len(audited), "listing": 0, "developer": 0,
             "mismatch": 0, "review": 0, "skipped": []}
    accepted_verdicts = {}
    for idx, doc in enumerate(audited):
        verdict = verdict_map.get(idx)
        if idx in ambiguous or verdict is None:
            # Incomplete/ambiguous answers never clear an existing mismatch.
            verdict = "mismatch" if doc.get("relevance") == "mismatch" else "review"
        stats[verdict] += 1
        accepted_verdicts[idx] = verdict
    written = _write_verdicts(slug, audited, accepted_verdicts)
    for idx, doc in enumerate(audited):
        if idx not in written:
            stats[accepted_verdicts[idx]] -= 1
            stats["skipped"].append(
                f'{doc.get("drive_name")} [{doc.get("doc_type")}] [source changed or remap pending]')
    return stats


def remove_mismatch(dev_slug: str, dry_run: bool = False) -> list[str]:
    # Keep the full audit snapshot so db can recheck version, visibility,
    # mapping and mismatch status atomically before invoking remove_document.
    docs = _audit_documents(dev_slug)
    removed = []
    for d in docs:
        if (d.get("relevance") == "mismatch"
                and (d.get("md5") or d.get("modified_time"))):
            removed.append(f'{d.get("drive_name")} [{d.get("doc_type")}]')
            if not dry_run:
                if db.remove_document_if_snapshot_matches(dev_slug, d):
                    log.info(f"[{dev_slug}] removed mismatch doc: {d.get('drive_name')}")
                else:
                    removed.pop()
    return removed


def main() -> None:
    parser = argparse.ArgumentParser(description="Audit document relevance per development")
    parser.add_argument("--dev", action="append", default=[], help="Dev slug(s); repeatable")
    parser.add_argument("--dry-run", action="store_true", help="Report only, no writes")
    parser.add_argument("--remove", action="store_true",
                        help="Delete documents flagged mismatch (after an audit run)")
    parser.add_argument("--limit", type=int, default=0, help="Max devs to audit (0 = all)")
    parser.add_argument("--resume", action="store_true",
                        help="Skip devs whose docs are all already flagged")
    parser.add_argument("--paid-audit", action="store_true",
                        help="Reserve the included files for relevance only; automatic extraction will be held")
    args = parser.parse_args()
    if not args.remove and not args.paid_audit:
        args.dry_run = True
    if not args.dry_run:
        config.ensure_dirs()
        db.init_db()

    if args.remove:
        wanted = set(args.dev) or None
        devs = [d for d in db.list_developments(limit=100000)
                if not wanted or d["slug"] in wanted]
        removed_total = []
        for dev in devs:
            removed_total += remove_mismatch(dev["slug"], args.dry_run)
        log.info(f"Removed/flagged {len(removed_total)} mismatch docs"
                 f"{' (DRY-RUN)' if args.dry_run else ''}:")
        for r in removed_total[:50]:
            log.info(f"  - {r}")
        return

    wanted = set(args.dev) or None
    devs = [d for d in db.list_developments(limit=100000)
            if not wanted or d["slug"] in wanted]
    if args.limit:
        devs = devs[:args.limit]

    totals = {"listing": 0, "developer": 0, "mismatch": 0, "review": 0}
    flagged = []
    done = 0
    log.info(f"Auditing {len(devs)} developments"
             f"{' (DRY-RUN — no writes)' if args.dry_run else ''}...")
    for dev in devs:
        stats = audit_dev(dev, args.dry_run, args.resume)
        totals["listing"] += stats["listing"]
        totals["developer"] += stats["developer"]
        totals["mismatch"] += stats["mismatch"]
        totals["review"] += stats["review"]
        if stats["mismatch"] or stats["review"]:
            flagged.append(stats)
        done += 1
        if done % 50 == 0 or done == len(devs):
            log.info(f"[{done}/{len(devs)}] cumulative totals: {totals}")

    log.info(f"=== Audit complete{'' if args.dry_run else ' (flags written)'} ===")
    log.info(f"totals: {totals}")
    log.info(f"{len(flagged)} developments have mismatch/review docs:")
    for s in flagged[:40]:
        log.info(f"  {s['slug']}: {s['listing']} listing, {s['developer']} developer, "
                 f"{s['mismatch']} mismatch, {s['review']} review")
        if s["skipped"]:
            for m in s["skipped"][:6]:
                log.info(f"      MISMATCH: {m}")
    log.info("'listing' feeds the listing description; 'developer' is kept for "
             "credibility in financial analysis; 'mismatch' = other-project/junk "
             "docs that don't belong (--remove deletes only these); 'review' "
             "needs a human.")


if __name__ == "__main__":
    main()
