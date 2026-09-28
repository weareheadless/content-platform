# -*- coding: utf-8 -*-
"""
Document-relevance audit — find documents that DON'T belong to a development.

Corporate portfolios, developer brochures about OTHER projects, and sold-out /
misclassified files often get attached to the wrong development (e.g. Zonna's
"brochure" was actually Archipelago International's corporate portfolio, which
hallucinated a 'golf' amenity). This script runs a cheap LLM over each
development's document manifest and flags non-matching docs.

Per document it classifies:
  keep     — belongs to this development
  mismatch — corporate/portfolio/other-project/misclassified doc (doesn't belong)
  review   — uncertain, needs a human

Flags are written to `documents.relevance`. With --remove, mismatch docs are
deleted from the catalog (documents + extractions). After cleanup, run
`smart_re_extract.py` (or `crawl_basetotal_pdfs.py`) to re-extract the affected
developments from their remaining, correct documents.

Usage:
  python scripts/audit_document_relevance.py --dry-run            # audit all, no writes
  python scripts/audit_document_relevance.py --dev zonna          # one dev (writes flags)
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
from mcp_server import extractor  # noqa: E402

config.ensure_dirs()
db.init_db()

logging.basicConfig(level=logging.INFO, format="%(asctime)s - %(levelname)s - %(message)s")
log = logging.getLogger("audit_document_relevance")


def _llm_json(prompt: str, max_tokens: int = 2000) -> dict | None:
    if not config.TEXT_API_KEY:
        log.warning("TEXT_API_KEY not set — skipping audit")
        return None
    for budget in (max_tokens, max_tokens * 2):
        try:
            content, _finish = extractor.chat_completion(
                messages=[{"role": "user", "content": prompt}],
                model=config.TEXT_MODEL_ACTUAL,
                max_tokens=budget,
                response_format={"type": "json_object"},
                timeout=180,
                api_key=config.TEXT_API_KEY,
                base_url=config.TEXT_BASE_URL,
                extra_body={"thinking": {"type": "disabled"}} if config.TEXT_DISABLE_THINKING else None,
            )
            if not content:
                continue
            return json.loads(content)
        except json.JSONDecodeError:
            continue
        except Exception as e:
            log.warning(f"LLM call failed: {e}")
            return None
    return None


def _snippet(doc: dict, max_chars: int = 500) -> str:
    """Short text snippet from a document's extracted text (or '' for images)."""
    tp = doc.get("text_path")
    if not tp:
        return ""
    p = Path(tp)
    if not p.exists():
        return ""
    txt = p.read_text(errors="ignore").strip()
    return txt[:max_chars]


def _manifest(dev: dict, docs: list[dict]) -> str:
    lines = []
    for i, d in enumerate(docs):
        snippet = _snippet(d).replace("\n", " ").replace("|", " ")
        lines.append(f'{i}. name="{d.get("drive_name")}" type={d.get("doc_type")} '
                     f'mime={d.get("mime_type")} snippet="{snippet[:220]}"')
    return "\n".join(lines)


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
    docs = db.get_documents(slug)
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

    prompt = PROMPT.format(dev_name=dev.get("name") or slug, dev_slug=slug,
                           location=dev.get("location") or "",
                           manifest=_manifest(dev, audited))
    result = _llm_json(prompt)
    if not result:
        log.warning(f"[{slug}] audit LLM call failed")
        return {"slug": slug, "docs": len(audited), "listing": 0, "developer": 0,
                "mismatch": 0, "review": 0, "skipped": []}

    verdicts = result.get("docs", [])
    verdict_map = {}
    for v in verdicts:
        try:
            idx = int(v.get("id"))
            verdict_map[idx] = v.get("verdict", "review")
        except (ValueError, TypeError):
            continue

    stats = {"slug": slug, "docs": len(audited), "listing": 0, "developer": 0,
             "mismatch": 0, "review": 0, "skipped": []}
    for idx, doc in enumerate(audited):
        verdict = verdict_map.get(idx, "listing")
        if verdict not in stats:
            verdict = "review"
        stats[verdict] += 1
        if dry_run:
            if verdict == "mismatch":
                stats["skipped"].append(f'{doc.get("drive_name")} [{doc.get("doc_type")}]')
        else:
            db.update_document_relevance(slug, doc["drive_file_id"], verdict)
    return stats


def remove_mismatch(dev_slug: str, dry_run: bool = False) -> list[str]:
    docs = db.get_documents(dev_slug)
    removed = []
    for d in docs:
        if d.get("relevance") == "mismatch":
            removed.append(f'{d.get("drive_name")} [{d.get("doc_type")}]')
            if not dry_run:
                db.remove_document(dev_slug, d["drive_file_id"])
                log.info(f"[{dev_slug}] removed mismatch doc: {d.get('drive_name')}")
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
    args = parser.parse_args()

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