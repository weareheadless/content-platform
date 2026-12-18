#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""Dry run for the bounded READ -> WRITE -> CHECK listing content flow.

Offline and read-only against the catalog:

    python scripts/dry_run_read_write_check.py --slugs via-55,aak-g01 --out /tmp/rwc --parallel 2
    python scripts/dry_run_read_write_check.py --inputs-only --slugs via-55
    python scripts/dry_run_read_write_check.py --help

Normal mode runs ``read_write_check.run(slug)`` per listing (this calls the
model unless the caller has injected/mock transport), writes ``<slug>.json``
and a self-contained side-by-side ``compare.html`` (CURRENT latest publication
revision vs NEW flow).  ``--inputs-only`` performs only STEP 0 (pure catalog
reads, no model call) and prints document count, character totals, truncation,
identity and displayed price.
"""
from __future__ import annotations

import argparse
import concurrent.futures
import html
import json
import re
import sqlite3
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

from mcp_server import config  # noqa: E402
from mcp_server import read_write_check as rwc  # noqa: E402

BLOCK_KEYS = ("seo_title", "meta_description", "intro_html", "description_html",
              "amenities_html")


def _readonly_conn() -> sqlite3.Connection:
    path = Path(config.CATALOG_DB)
    conn = sqlite3.connect(f"file:{path.as_posix()}?mode=ro", uri=True)
    conn.row_factory = sqlite3.Row
    return conn


def _decode_json(value, default):
    if value in (None, ""):
        return default
    if isinstance(value, (dict, list)):
        return value
    try:
        parsed = json.loads(value)
    except (TypeError, ValueError):
        return default
    return parsed if isinstance(parsed, (dict, list)) else default


def _parse_spec_rows(amenities_html: str | None) -> list[dict]:
    if not amenities_html:
        return []
    rows = []
    for raw_label, raw_value in re.findall(
            r"(?is)<li\b[^>]*>\s*<strong>(.*?)</strong>\s*(.*?)</li>",
            str(amenities_html)):
        label = html.unescape(re.sub(r"<[^>]+>", "", raw_label)).strip().rstrip(":").strip()
        value = html.unescape(re.sub(r"<[^>]+>", " ", raw_value)).strip()
        if label:
            rows.append({"label": label, "value": value})
    return rows


def load_current(slug: str) -> dict:
    """Latest succeeded publication revision for one development (read-only)."""
    conn = _readonly_conn()
    try:
        row = conn.execute(
            """SELECT * FROM publication_revisions
               WHERE dev_slug=? AND target='mcp' AND status='succeeded'
               ORDER BY draft_revision DESC, id DESC LIMIT 1""",
            (slug,),
        ).fetchone()
        if row is None:
            row = conn.execute(
                """SELECT * FROM publication_revisions
                   WHERE dev_slug=? AND status='succeeded'
                   ORDER BY id DESC LIMIT 1""",
                (slug,),
            ).fetchone()
    finally:
        conn.close()
    if row is None:
        return {"available": False, "note": "no succeeded publication_revisions row"}
    row = dict(row)
    generated = _decode_json(row.get("generated_content_json"), {})
    generated = generated if isinstance(generated, dict) else {}
    payload = _decode_json(row.get("payload_json"), {})
    payload = payload if isinstance(payload, dict) else {}
    omitted = _decode_json(row.get("review_omitted_fields"), None)
    if omitted is None:
        omitted = payload.get("_review_omitted_fields") or []
    withheld = generated.get("copy_withheld") or []
    warnings = generated.get("copy_warnings") or []

    en = {key: generated.get(key) for key in BLOCK_KEYS
          if str(generated.get(key) or "").strip()}
    es_src = generated.get("es") if isinstance(generated.get("es"), dict) else {}
    es = {key: es_src.get(key) for key in BLOCK_KEYS
          if str(es_src.get(key) or "").strip()}
    spec_en = _parse_spec_rows(en.get("amenities_html"))
    spec_es = _parse_spec_rows(es.get("amenities_html"))

    withheld_notes = []
    if omitted:
        withheld_notes.append("review omitted fields: " + ", ".join(str(x) for x in omitted))
    if withheld:
        withheld_notes.append("copy withheld blocks: " + ", ".join(str(x) for x in withheld))
    for lang, rows in (("EN", spec_en), ("ES", spec_es)):
        for entry in rows:
            if entry["value"] in ("N/A", "N/D"):
                withheld_notes.append(f"{lang} {entry['label']} = {entry['value']}")
    return {
        "available": True,
        "revision_id": row.get("id"),
        "target": row.get("target"),
        "status": row.get("status"),
        "created_at": row.get("created_at"),
        "draft_revision": row.get("draft_revision"),
        "en": en,
        "es": es,
        "spec_rows": {"en": spec_en, "es": spec_es},
        "omitted_fields": omitted,
        "copy_withheld": withheld,
        "copy_warnings": warnings,
        "withheld_notes": withheld_notes,
    }


def run_inputs_only(slugs: list[str]) -> int:
    status = 0
    for slug in slugs:
        try:
            inputs = rwc.load_inputs(slug)
        except Exception as exc:  # noqa: BLE001 - report operator error cleanly
            print(f"ERROR {slug}: {exc}", file=sys.stderr)
            status = 1
            continue
        stats = inputs.get("source_stats") or {}
        summary = {
            "slug": slug,
            "identity": inputs.get("identity"),
            "price_display": inputs.get("price_display"),
            "document_count": stats.get("document_count"),
            "chars_total": stats.get("chars_total"),
            "chars_used": stats.get("chars_used"),
            "truncated": stats.get("truncated"),
            "truncated_documents": stats.get("truncated_documents") or [],
            "omitted_documents": stats.get("omitted_documents") or [],
        }
        print(f"slug: {slug}")
        print(f"  identity: {json.dumps(summary['identity'], ensure_ascii=False)}")
        print(f"  price_display: {summary['price_display']}")
        print(f"  documents: {summary['document_count']}")
        print(f"  chars_total: {summary['chars_total']} "
              f"(used: {summary['chars_used']}, limit: {rwc.MAX_SOURCE_CHARS})")
        print(f"  truncated: {summary['truncated']}")
        if summary["truncated_documents"] or summary["omitted_documents"]:
            print("  truncated_documents: "
                  + json.dumps(summary["truncated_documents"], ensure_ascii=False))
            print("  omitted_documents: "
                  + json.dumps(summary["omitted_documents"], ensure_ascii=False))
        if not stats.get("document_count"):
            status = 1
    return status


# ── self-contained comparison HTML ──────────────────────────────────────────

def _e(value) -> str:
    return html.escape(str(value if value is not None else ""), quote=True)


def _json_block(value) -> str:
    return f"<pre>{_e(json.dumps(value, ensure_ascii=False, indent=2, default=str))}</pre>"


def _rich_block(content: str | None) -> str:
    if not str(content or "").strip():
        return "<p class='muted'>(absent / empty)</p>"
    return (
        f"<div class='rendered'>{content}</div>"
        f"<details><summary>HTML source</summary><pre>{_e(content)}</pre></details>"
    )


def _spec_table(rows: list[dict]) -> str:
    if not rows:
        return "<p class='muted'>(no spec rows present / withheld)</p>"
    body = "".join(
        f"<tr><td>{_e(row.get('label'))}</td><td>{_e(row.get('value'))}</td></tr>"
        for row in rows
    )
    return f"<table><thead><tr><th>Label</th><th>Value</th></tr></thead><tbody>{body}</tbody></table>"


def _block_rows(blocks: dict) -> str:
    parts = []
    for key in BLOCK_KEYS:
        if key in blocks:
            parts.append(f"<h4>{_e(key)}</h4>{_rich_block(blocks.get(key))}")
    for key, value in blocks.items():
        if key not in BLOCK_KEYS:
            parts.append(f"<h4>{_e(key)}</h4><pre>{_e(value)}</pre>")
    return "".join(parts) or "<p class='muted'>(no blocks)</p>"


def _facts_table(facts: dict | None) -> str:
    if not isinstance(facts, dict):
        return "<p class='muted'>(no verified facts)</p>"
    rows = []
    for field in rwc.FACT_FIELDS:
        entry = facts.get(field)
        if not entry:
            rows.append(f"<tr><td>{_e(field)}</td><td class='muted'>null</td>"
                        "<td class='muted'>—</td></tr>")
            continue
        if field in rwc.LIST_FIELDS:
            items = entry.get("items") or []
            value_html = "<br>".join(
                f"<strong>{_e(item.get('value'))}</strong>" for item in items
            ) or "<span class='muted'>empty</span>"
            quotes_html = "<br>".join(
                "<em>" + _e(f"{q.get('document_id')}: {q.get('quote')}") + "</em>"
                for item in items for q in item.get("quotes") or []
            )
        else:
            value_html = _e(json.dumps(entry.get("value"), ensure_ascii=False))
            if entry.get("basis"):
                value_html += f" <span class='muted'>({_e(entry.get('basis'))})</span>"
            quotes_html = "<br>".join(
                "<em>" + _e(f"{q.get('document_id')}: {q.get('quote')}") + "</em>"
                for q in entry.get("quotes") or []
            )
        quote_cell = quotes_html or "<span class='muted'>—</span>"
        rows.append(
            f"<tr><td>{_e(field)}</td><td>{value_html}</td>"
            f"<td>{quote_cell}</td></tr>")
    return ("<table><thead><tr><th>Field</th><th>Verified value</th>"
            "<th>Quotes</th></tr></thead><tbody>" + "".join(rows) + "</tbody></table>")


def _findings_block(findings: list[dict]) -> str:
    if not findings:
        return "<p class='muted'>(none)</p>"
    parts = []
    for round_entry in findings:
        round_name = _e(round_entry.get("round"))
        checker = round_entry.get("findings") or []
        code = round_entry.get("code_number_findings") or []
        rewritten = round_entry.get("rewrite_blocks") or []
        parts.append(f"<h4>round: {round_name}</h4>")
        if rewritten:
            parts.append(f"<p>rewritten blocks: {_e(', '.join(rewritten))}</p>")
        parts.append("<p><strong>checker findings:</strong></p>")
        parts.append(_json_block(checker) if checker else "<p class='muted'>(none)</p>")
        parts.append("<p><strong>code number findings:</strong></p>")
        parts.append(_json_block(code) if code else "<p class='muted'>(none)</p>")
    return "".join(parts)


def render_compare_html(slugs: list[str], results: dict[str, dict],
                        current: dict[str, dict]) -> str:
    index_items = []
    sections = []
    for slug in slugs:
        result = results.get(slug) or {}
        cur = current.get(slug) or {}
        status = result.get("status") or "error"
        calls = (result.get("model_calls") or {}).get("count", 0)
        index_items.append(
            f'<li><a href="#listing-{_e(slug)}">{_e(slug)}</a> '
            f'<span class="badge">{_e(status)}</span> '
            f'<span class="muted">{calls} model call(s)</span></li>'
        )
        # CURRENT
        if cur.get("available"):
            current_html = (
                f"<p><strong>revision {_e(cur.get('revision_id'))}</strong> "
                f"({_e(cur.get('target'))}, {_e(cur.get('status'))}, "
                f"{_e(cur.get('created_at'))})</p>"
                "<h4>Withheld / N/A</h4>"
                + ("<ul>" + "".join(f"<li>{_e(x)}</li>"
                                    for x in cur.get("withheld_notes") or [])
                   + "</ul>" if cur.get("withheld_notes") else "<p class='muted'>(none)</p>")
                + "<h4>Spec rows as published (EN)</h4>"
                + _spec_table((cur.get("spec_rows") or {}).get("en") or [])
                + "<h4>Spec rows as published (ES)</h4>"
                + _spec_table((cur.get("spec_rows") or {}).get("es") or [])
                + "<h4>English blocks</h4>" + _block_rows(cur.get("en") or {})
                + "<h4>Spanish blocks</h4>" + _block_rows(cur.get("es") or {})
                + ("<details><summary>copy warnings</summary>"
                   + _json_block(cur.get("copy_warnings"))
                   + "</details>" if cur.get("copy_warnings") else "")
            )
        else:
            current_html = f"<p class='muted'>{_e(cur.get('note') or 'unavailable')}</p>"

        # NEW
        errors = result.get("errors") or []
        new_html = (
            "<p><strong>status:</strong> " + _e(status) + "</p>"
            + ("<div class='error'><strong>errors:</strong><ul>"
               + "".join(f"<li>{_e(item)}</li>" for item in errors) + "</ul></div>"
               if errors else "")
            + "<h4>Identity / price display</h4>"
            + _json_block({"identity": result.get("identity"),
                           "price_display": result.get("price_display")})
            + "<h4>Sources / truncation</h4>"
            + _json_block({"sources": result.get("sources"),
                           "source_truncation": result.get("source_truncation")})
            + "<h4>Spec rows (EN / ES)</h4>"
            + _spec_table((result.get("spec_rows") or {}).get("en") or [])
            + _spec_table((result.get("spec_rows") or {}).get("es") or [])
            + "<h4>Verified facts with quotes</h4>"
            + _facts_table(result.get("verified_facts"))
            + "<h4>Rejected items</h4>"
            + (_json_block(result.get("rejected")) if result.get("rejected")
               else "<p class='muted'>(none)</p>")
            + "<h4>Final bundle — English</h4>"
            + _block_rows(result.get("bundle") or {})
            + "<h4>Final bundle — Spanish</h4>"
            + _block_rows((result.get("bundle") or {}).get("es") or {})
            + "<h4>Findings per round</h4>"
            + _findings_block(result.get("findings") or [])
            + "<h4>Removed sentences</h4>"
            + (_json_block(result.get("removed_sentences"))
               if result.get("removed_sentences")
               else "<p class='muted'>(none)</p>")
            + "<h4>Audit (fact_suspicion)</h4>"
            + (_json_block(result.get("audit")) if result.get("audit")
               else "<p class='muted'>(none)</p>")
            + "<h4>Model calls</h4>"
            + _json_block(result.get("model_calls"))
        )
        sections.append(
            f'<section id="listing-{_e(slug)}">'
            f"<h2>{_e(slug)} <span class='badge'>{_e(status)}</span></h2>"
            "<div class='cols'>"
            f"<div class='col current'><h3>CURRENT (latest publication)</h3>{current_html}</div>"
            f"<div class='col new'><h3>NEW (READ → WRITE → CHECK)</h3>{new_html}</div>"
            "</div></section>"
        )

    style = """
    :root { color-scheme: light; }
    body { font-family: system-ui, -apple-system, Segoe UI, Roboto, sans-serif;
           margin: 0; padding: 24px; background: #f5f6f7; color: #17191c;
           line-height: 1.45; }
    h1 { margin: 0 0 12px; font-size: 24px; }
    h2 { margin: 28px 0 10px; border-bottom: 2px solid #ccd2d8; padding-bottom: 6px; }
    h3 { margin: 0 0 10px; font-size: 16px; }
    h4 { margin: 16px 0 6px; font-size: 13px; text-transform: uppercase;
         letter-spacing: .03em; color: #45505c; }
    nav { background: #fff; border: 1px solid #d7dde3; border-radius: 8px;
          padding: 12px 18px; margin-bottom: 18px; }
    nav ul { margin: 0; padding-left: 18px; }
    .cols { display: grid; grid-template-columns: 1fr 1fr; gap: 18px;
            align-items: start; }
    @media (max-width: 1000px) { .cols { grid-template-columns: 1fr; } }
    .col { background: #fff; border: 1px solid #d7dde3; border-radius: 8px;
           padding: 14px 16px; min-width: 0; overflow-wrap: anywhere; }
    .col.current { border-top: 4px solid #8a94a0; }
    .col.new { border-top: 4px solid #2d7a46; }
    .rendered { border: 1px dashed #cfd6dd; border-radius: 6px; padding: 10px;
                background: #fbfcfd; margin: 6px 0; }
    pre { white-space: pre-wrap; word-break: break-word; background: #f1f3f5;
          padding: 8px; border-radius: 5px; font-size: 12px; }
    table { border-collapse: collapse; width: 100%; margin: 6px 0 12px;
            font-size: 13px; }
    th, td { border: 1px solid #d7dde3; padding: 5px 7px; vertical-align: top;
             text-align: left; }
    th { background: #eef1f4; }
    .muted { color: #6b7480; }
    .badge { display: inline-block; font-size: 11px; padding: 2px 7px;
             border-radius: 999px; background: #e7ebef; color: #303840;
             vertical-align: middle; }
    .error { background: #fdecec; border: 1px solid #efb4b4; padding: 8px;
             border-radius: 6px; }
    details { margin: 6px 0; }
    summary { cursor: pointer; color: #3c4650; font-size: 12px; }
    """
    return (
        "<!doctype html><html lang='en'><head><meta charset='utf-8'>"
        "<meta name='viewport' content='width=device-width, initial-scale=1'>"
        "<title>Dry run: current vs new listing content flow</title>"
        f"<style>{style}</style></head><body>"
        "<h1>Dry run: CURRENT publication vs NEW READ → WRITE → CHECK</h1>"
        "<p class='muted'>Side-by-side comparison; generated from read-only "
        "catalog rows and flow results.</p>"
        "<nav><strong>Index</strong><ul>" + "".join(index_items) + "</ul></nav>"
        + "".join(sections)
        + "</body></html>"
    )


def _last_error_line(errors) -> str:
    if not errors:
        return ""
    text = str(errors[-1] or "")
    lines = [line.strip() for line in text.splitlines() if line.strip()]
    return lines[-1] if lines else ""


def _safe_result(slug: str, result) -> dict:
    if isinstance(result, dict):
        return result
    return {
        "slug": slug, "status": "failed", "errors": [str(result)],
        "model_calls": {"count": 0, "provider": None, "providers": [],
                        "durations": [], "calls": []},
    }


def build_stability(slugs: list[str],
                    runs: dict[str, dict[int, dict]]) -> dict:
    """Per slug and per EN spec field, each run's value and agreement."""
    report = {}
    for slug in slugs:
        ordered = [runs.get(slug, {}).get(index) or {}
                   for index in sorted(runs.get(slug, {}))]
        statuses = [result.get("status") for result in ordered]
        row_maps: list[dict] = []
        labels: list[str] = []
        for result in ordered:
            spec = result.get("spec_rows") or {}
            en_rows = spec.get("en") or []
            row_values = {}
            for row in en_rows:
                if not isinstance(row, dict):
                    continue
                label = str(row.get("label"))
                if label not in labels:
                    labels.append(label)
                row_values[label] = row.get("value")
            row_maps.append(row_values)
        fields = {}
        for label in labels:
            values = [row_map.get(label) for row_map in row_maps]
            fields[label] = {
                "values": values,
                "agree": all(value == values[0] for value in values[1:]),
            }
        report[slug] = {
            "runs": len(ordered),
            "status": {
                "values": statuses,
                "agree": all(status == statuses[0] for status in statuses[1:]),
            },
            "spec_fields": fields,
            "all_spec_fields_agree": all(
                entry["agree"] for entry in fields.values()),
        }
    return report


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(
        description="Dry-run the bounded READ -> WRITE -> CHECK listing flow.",
        epilog="Example: --slugs via-55,aak-g01 --out /tmp/rwc --parallel 2",
    )
    parser.add_argument("--slugs", required=True,
                        help="Comma-separated development slugs (e.g. a,b,c)")
    parser.add_argument("--out", help="Output directory for <slug>.json and compare.html")
    parser.add_argument("--parallel", type=int, default=2,
                        help="Parallel listings to run (default: 2)")
    parser.add_argument("--repeat", type=int, default=1,
                        help="Run each slug N times; writes <slug>.run<k>.json "
                             "and stability.json (default: 1)")
    parser.add_argument("--inputs-only", action="store_true",
                        help="STEP 0 only: load inputs and print summary; no model calls")
    args = parser.parse_args(argv)
    slugs = [item.strip() for item in str(args.slugs).split(",") if item.strip()]
    if not slugs:
        parser.error("--slugs must name at least one slug")
    if args.inputs_only:
        return run_inputs_only(slugs)
    if not args.out:
        parser.error("--out DIR is required unless --inputs-only is used")
    repeat = int(args.repeat or 1)
    if repeat < 1:
        parser.error("--repeat must be at least 1")
    out_dir = Path(args.out)
    out_dir.mkdir(parents=True, exist_ok=True)

    runs: dict[str, dict[int, dict]] = {slug: {} for slug in slugs}
    workers = max(1, int(args.parallel or 2))
    with concurrent.futures.ThreadPoolExecutor(max_workers=workers) as pool:
        futures = {
            pool.submit(rwc.run, slug): (slug, index)
            for slug in slugs for index in range(1, repeat + 1)
        }
        for future in concurrent.futures.as_completed(futures):
            slug, index = futures[future]
            try:
                runs[slug][index] = _safe_result(slug, future.result())
            except Exception as exc:  # noqa: BLE001 - keep other slugs running
                runs[slug][index] = _safe_result(
                    slug, f"{type(exc).__name__}: {exc}")

    results = {slug: runs[slug].get(1) or _safe_result(slug, "missing result")
               for slug in slugs}
    current = {}
    for slug in slugs:
        try:
            current[slug] = load_current(slug)
        except Exception as exc:  # noqa: BLE001
            current[slug] = {"available": False, "note": str(exc)}
    for slug in slugs:
        for index in range(1, repeat + 1):
            result = runs[slug].get(index) or _safe_result(slug, "missing result")
            filename = (f"{slug}.json" if repeat == 1
                        else f"{slug}.run{index}.json")
            (out_dir / filename).write_text(
                json.dumps(result, ensure_ascii=False, indent=2, default=str),
                encoding="utf-8",
            )
            calls = (result.get("model_calls") or {}).get("count", 0)
            errors = result.get("errors") or []
            last_error = _last_error_line(errors)
            label = slug if repeat == 1 else f"{slug} run {index}/{repeat}"
            print(f"{label}: {result.get('status')} calls={calls}"
                  + (f" errors={len(errors)}" if errors else "")
                  + (f" last_error={last_error}" if last_error else ""))
    if repeat > 1:
        stability = build_stability(slugs, runs)
        (out_dir / "stability.json").write_text(
            json.dumps(stability, ensure_ascii=False, indent=2, default=str),
            encoding="utf-8",
        )
    (out_dir / "compare.html").write_text(
        render_compare_html(slugs, results, current), encoding="utf-8",
    )
    print(f"wrote {out_dir / 'compare.html'}")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
