# -*- coding: utf-8 -*-
"""
Inspect the MCP catalog — visualize the DB and extraction results.

Usage:
  python scripts/inspect_catalog.py overview
  python scripts/inspect_catalog.py search <query>
  python scripts/inspect_catalog.py dev <slug-or-name>
  python scripts/inspect_catalog.py text <dev_slug> <drive_file_id>
  python scripts/inspect_catalog.py leads [--limit N]
  python scripts/inspect_catalog.py crawl
  python scripts/inspect_catalog.py docs [--type TYPE] [--limit N]
"""
import argparse
import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

from mcp_server import config, db  # noqa: E402
from mcp_server import extract_info  # noqa: E402

# ── Formatting helpers ──────────────────────────────────────────────────────

def _fmt_bytes(n):
    if not n:
        return "—"
    n = int(n)
    for unit in ("B", "KB", "MB", "GB"):
        if n < 1024:
            return f"{n:.1f}{unit}" if unit != "B" else f"{n}B"
        n /= 1024
    return f"{n:.1f}TB"


def _fmt_date(iso):
    if not iso:
        return "—"
    return iso[:10] if len(iso) >= 10 else iso


def _hr(title):
    print(f"\n{'=' * 60}")
    print(f"  {title}")
    print(f"{'=' * 60}")


# ── Commands ────────────────────────────────────────────────────────────────

def cmd_overview():
    _hr("CATALOG OVERVIEW")
    print(f"Developments : {db.count_developments()}")
    print(f"Documents    : {db.count_documents()}")
    conn = db.get_conn()

    # Documents by type
    rows = conn.execute(
        "SELECT doc_type, COUNT(*) n FROM documents GROUP BY doc_type ORDER BY n DESC"
    ).fetchall()
    print("\nDocuments by type:")
    for r in rows:
        print(f"  {r['doc_type']:20s} {r['n']}")

    # Extraction engines
    rows = conn.execute(
        """SELECT COALESCE(ocr_engine, 'none') engine, COUNT(*) n,
                  SUM(CASE WHEN text_chars > 0 THEN 1 ELSE 0 END) with_text
           FROM documents GROUP BY engine ORDER BY n DESC"""
    ).fetchall()
    print("\nExtraction engine:")
    for r in rows:
        print(f"  {r['engine']:10s} {r['n']:4d} docs  ({r['with_text']} with text)")

    # Text coverage
    rows = conn.execute(
        """SELECT COUNT(*) total,
                  SUM(CASE WHEN text_chars > 0 THEN 1 ELSE 0 END) with_text,
                  SUM(text_chars) total_chars
           FROM documents WHERE local_path LIKE '%.pdf'"""
    ).fetchone()
    if rows and rows["total"]:
        pct = 100 * rows["with_text"] / rows["total"]
        print(f"\nPDF text coverage: {rows['with_text']}/{rows['total']} ({pct:.0f}%) "
              f"— {rows['total_chars']:,} chars extracted")

    # Leads
    n_leads = conn.execute("SELECT COUNT(*) n FROM leads").fetchone()["n"]
    print(f"\nLeads captured : {n_leads}")

    # Structured extractions
    n_ext = conn.execute("SELECT COUNT(*) n FROM extracted").fetchone()["n"]
    print(f"Extractions    : {n_ext}")

    # Crawl state
    rows = conn.execute(
        "SELECT status, COUNT(*) n FROM crawl_state GROUP BY status"
    ).fetchall()
    print("\nCrawl state:")
    for r in rows:
        print(f"  {r['status']:10s} {r['n']}")

    # Storage size
    total = sum(f.stat().st_size for f in config.STORAGE_DIR.rglob("*") if f.is_file())
    print(f"\nStorage       : {_fmt_bytes(total)}")


def cmd_search(query):
    _hr(f"SEARCH: '{query}'")
    conn = db.get_conn()
    rows = conn.execute(
        """SELECT slug, name, location, property_type, delivery,
                  (SELECT COUNT(*) FROM documents d WHERE d.dev_slug = developments.slug) n_docs
           FROM developments
           WHERE lower(name) LIKE ? OR lower(location) LIKE ? OR slug LIKE ?
           ORDER BY name LIMIT 30""",
        (f"%{query.lower()}%", f"%{query.lower()}%", f"%{db.slugify(query)}%"),
    ).fetchall()
    if not rows:
        print("No matches.")
        return
    print(f"{'slug':24s} {'name':24s} {'location':18s} {'type':10s} {'delivery':10s} docs")
    print("-" * 100)
    for r in rows:
        print(f"{r['slug'][:24]:24s} {r['name'][:24]:24s} "
              f"{(r['location'] or '—')[:18]:18s} {(r['property_type'] or '—')[:10]:10s} "
              f"{(r['delivery'] or '—')[:10]:10s} {r['n_docs']}")


def cmd_dev(name):
    dev = db.get_development_by_name(name) or db.get_development(name)
    if not dev:
        print(f"Development '{name}' not found. Try: search <query>")
        return

    _hr(f"DEVELOPMENT: {dev['name']}  ({dev['slug']})")
    for field, label in [
        ("location", "Location"), ("property_type", "Type"), ("delivery", "Delivery"),
        ("zone", "Zone"), ("marketer", "Marketer"), ("status", "Status"),
        ("price_range", "Price range"), ("unit_configs", "Units"),
        ("last_verified", "Last verified"), ("source", "Source"),
        ("drive_url", "Drive URL"),
    ]:
        if dev.get(field):
            print(f"  {label:14s}: {dev[field]}")

    docs = db.get_documents(dev["slug"])
    if not docs:
        print("\n  No documents yet.")
        return

    print(f"\n  Documents ({len(docs)}):")
    print(f"  {'type':18s} {'engine':8s} {'chars':>7s} {'size':>8s}  name")
    print("  " + "-" * 90)
    for d in sorted(docs, key=lambda x: (x["doc_type"], x["drive_name"] or "")):
        engine = d.get("ocr_engine") or ("image" if not str(d.get("local_path", "")).endswith(".pdf") else "none")
        print(f"  {d['doc_type'][:18]:18s} {engine[:8]:8s} "
              f"{d.get('text_chars') or 0:7d} {_fmt_bytes(d.get('size_bytes')):>8s}  "
              f"{(d.get('drive_name') or '')[:50]}")
        print(f"      id={d['drive_file_id']}  modified={_fmt_date(d.get('modified_time'))}")


def cmd_text(dev_slug, file_id):
    doc = db.get_document_by_drive_id(dev_slug, file_id)
    if not doc:
        print(f"Document {file_id} not found for {dev_slug}.")
        return
    _hr(f"TEXT: {doc.get('drive_name')}  ({doc.get('doc_type')}, "
        f"engine={doc.get('ocr_engine') or 'none'}, {doc.get('text_chars') or 0} chars)")
    if not doc.get("text_path"):
        print("No extracted text for this document.")
        return
    tp = Path(doc["text_path"])
    if not tp.exists():
        print(f"Text file missing: {tp}")
        return
    text = tp.read_text(encoding="utf-8", errors="ignore")
    print(text[:4000])
    if len(text) > 4000:
        print(f"\n... ({len(text) - 4000} more chars)")


def cmd_leads(limit):
    _hr(f"LEADS (last {limit})")
    conn = db.get_conn()
    rows = conn.execute(
        "SELECT id, email, dev_name, dev_slug, query_text, notified, "
        "callback_requested, callback_phone, callback_notes, preferred_contact, created_at "
        "FROM leads ORDER BY id DESC LIMIT ?", (limit,)
    ).fetchall()
    if not rows:
        print("No leads yet.")
        return
    for r in rows:
        cb = "📞" if r["callback_requested"] else "  "
        print(f"  {cb} #{r['id']:4d} {r['email']:35s} -> {r['dev_name'] or r['dev_slug'] or '—':25s} "
              f"notified={r['notified']}  {_fmt_date(r['created_at'])}")
        if r["query_text"]:
            print(f"        query: {r['query_text']}")
        if r["callback_requested"]:
            print(f"        CALLBACK: phone={r['callback_phone'] or '—'} "
                  f"preferred={r['preferred_contact'] or '—'} notes={r['callback_notes'] or '—'}")


def cmd_crawl():
    _hr("CRAWL STATE")
    conn = db.get_conn()
    rows = conn.execute(
        """SELECT c.dev_slug, d.name, c.status, c.files_found, c.files_downloaded,
                  c.error, c.finished_at
           FROM crawl_state c LEFT JOIN developments d ON d.slug = c.dev_slug
           ORDER BY c.dev_slug"""
    ).fetchall()
    if not rows:
        print("No crawl state yet.")
        return
    for r in rows:
        print(f"  {r['dev_slug'][:24]:24s} {r['status']:10s} "
              f"found={r['files_found'] or 0:4d} dl={r['files_downloaded'] or 0:4d}  "
              f"{_fmt_date(r['finished_at'])}")
        if r["error"]:
            print(f"      ERROR: {r['error'][:120]}")


def cmd_docs(doc_type, limit):
    _hr(f"DOCUMENTS (type={doc_type or 'all'}, limit={limit})")
    conn = db.get_conn()
    q = """SELECT d.dev_slug, dev.name, d.doc_type, d.drive_name, d.ocr_engine,
                  d.text_chars, d.size_bytes, d.modified_time
           FROM documents d JOIN developments dev ON dev.slug = d.dev_slug"""
    params = []
    if doc_type:
        q += " WHERE d.doc_type = ?"
        params.append(doc_type)
    q += " ORDER BY d.dev_slug, d.doc_type LIMIT ?"
    params.append(limit)
    rows = conn.execute(q, params).fetchall()
    if not rows:
        print("No documents.")
        return
    print(f"{'dev':22s} {'type':18s} {'engine':8s} {'chars':>7s} {'size':>8s}  name")
    print("-" * 100)
    for r in rows:
        engine = r["ocr_engine"] or ("image" if not str(r["local_path"] or "").endswith(".pdf") else "none")
        print(f"{r['dev_slug'][:22]:22s} {r['doc_type'][:18]:18s} {engine[:8]:8s} "
              f"{r['text_chars'] or 0:7d} {_fmt_bytes(r['size_bytes']):>8s}  "
              f"{(r['drive_name'] or '')[:45]}")


def cmd_extract(dev_slug):
    """Show structured extraction results for a development."""
    dev = db.get_development(dev_slug) or db.get_development_by_name(dev_slug)
    if not dev:
        print(f"Development '{dev_slug}' not found.")
        return
    _hr(f"STRUCTURED EXTRACTION: {dev['name']}")
    extractions = extract_info.get_extractions_for_dev(dev["slug"])
    if not extractions:
        print("No extractions yet. Run: python scripts/extract_basetotal_text.py --dev <slug>")
        return
    import json
    for ex in extractions:
        print(f"\n--- {ex['doc_type']} ({ex['drive_file_id'][:12]}...) model={ex.get('model')}")
        print(json.dumps(ex["data"], indent=1, ensure_ascii=False))


def cmd_validate(limit=20, show_all=False):
    """Validate developments against the completeness gate."""
    from mcp_server import validation

    results = validation.validate_all()
    summary = validation.summarize(results)
    _hr("VALIDATION SUMMARY")
    print(f"Total: {summary['total']} | Valid: {summary['valid']} | "
          f"Invalid: {summary['invalid']} | With docs: {summary['with_docs']}")
    print(f"Missing location: {summary['missing_location']} | "
          f"Missing price/description: {summary['missing_price_or_description']} | "
          f"Missing amenities: {summary['missing_amenities']}")

    # Show invalid devs (or all if --all).
    shown = results if show_all else [r for r in results if not r["valid"]]
    shown = shown[:limit]
    if not shown:
        print("\nNo developments to show.")
        return
    _hr("DEVELOPMENTS")
    for r in shown:
        dev = db.get_development(r["slug"])
        name = dev["name"] if dev else r["slug"]
        status = "✅" if r["valid"] else "❌"
        missing = ", ".join(r["missing"]) if r["missing"] else "complete"
        docs = "docs" if r["has_docs"] else "no docs"
        print(f"  {status} {name} ({r['slug']}) — {missing} — {docs}")
        print(f"      ↳ {r['reason']}")


def main():
    parser = argparse.ArgumentParser(description="Inspect the MCP catalog")
    sub = parser.add_subparsers(dest="cmd", required=True)

    sub.add_parser("overview", help="Catalog summary stats")
    p_search = sub.add_parser("search", help="Search developments")
    p_search.add_argument("query")
    p_dev = sub.add_parser("dev", help="Development detail + documents")
    p_dev.add_argument("name")
    p_text = sub.add_parser("text", help="Show extracted text for a document")
    p_text.add_argument("dev_slug")
    p_text.add_argument("file_id")
    p_leads = sub.add_parser("leads", help="List captured leads")
    p_leads.add_argument("--limit", type=int, default=20)
    sub.add_parser("crawl", help="Crawl state")
    p_docs = sub.add_parser("docs", help="List documents")
    p_docs.add_argument("--type", default=None)
    p_docs.add_argument("--limit", type=int, default=50)
    p_extract = sub.add_parser("extract", help="Show structured extraction for a development")
    p_extract.add_argument("dev_slug")
    p_validate = sub.add_parser("validate", help="Validate developments (completeness gate)")
    p_validate.add_argument("--limit", type=int, default=20, help="Show first N invalid devs")
    p_validate.add_argument("--all", action="store_true", help="Show all devs, not just invalid")

    args = parser.parse_args()
    config.ensure_dirs()
    db.init_db()

    {
        "overview": lambda: cmd_overview(),
        "search": lambda: cmd_search(args.query),
        "dev": lambda: cmd_dev(args.name),
        "text": lambda: cmd_text(args.dev_slug, args.file_id),
        "leads": lambda: cmd_leads(args.limit),
        "crawl": lambda: cmd_crawl(),
        "docs": lambda: cmd_docs(args.type, args.limit),
        "extract": lambda: cmd_extract(args.dev_slug),
        "validate": lambda: cmd_validate(args.limit, args.all),
    }[args.cmd]()


if __name__ == "__main__":
    main()