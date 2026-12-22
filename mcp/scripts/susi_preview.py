#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""Read-only Susi Wix write preview (JSON + Markdown)."""
from __future__ import annotations

import argparse
import json
import sys
from datetime import datetime, timezone
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

from mcp_server import susi_preview  # noqa: E402


def _render_markdown(result: dict) -> str:
    totals = result.get("totals") or {}
    labels = result.get("defect_labels") or {}
    lines = [
        f"# Susi Wix write preview — {result.get('generated_at', '')[:10]}",
        "",
        f"- Snapshot: `{result.get('snapshot_path')}`",
        f"- Remote source: `{result.get('remote_source')}` "
        f"({result.get('remote_item_count', 0)} raw items)",
        f"- Runtime: {result.get('runtime_seconds', 0)}s",
        f"- Rows: {totals.get('rows', 0)} "
        f"(updates: {totals.get('updates', 0)}, "
        f"creates: {totals.get('creates', 0)}, "
        f"unmatched_remote: {totals.get('unmatched_remote', 0)})",
        "",
        "## Changed fields",
        "",
    ]
    changed = totals.get("changed_fields") or {}
    if changed:
        lines.extend(["| field | rows |", "| --- | ---: |"])
        for field, count in changed.items():
            lines.append(f"| `{field}` | {count} |")
    else:
        lines.append("None.")

    lines.extend(["", "## Defects by kind", ""])
    defects = totals.get("defects_by_kind") or {}
    examples = totals.get("defect_examples") or {}
    lines.extend([
        "| kind | description | count | example slugs |",
        "| --- | --- | ---: | --- |",
    ])
    for kind in sorted(defects):
        slugs = ", ".join(examples.get(kind) or [])
        lines.append(
            f"| {kind} | {labels.get(kind, '')} | {defects[kind]} | {slugs} |"
        )

    missing = result.get("missing_from_snapshot") or []
    lines.extend(["", "## Catalog-linked developments missing from snapshot", ""])
    if missing:
        lines.extend(["| slug | wix item id | link state |", "| --- | --- | --- |"])
        for entry in missing:
            lines.append(
                f"| `{entry.get('slug')}` | `{entry.get('wix_item_id')}` | "
                f"{entry.get('link_state')} |"
            )
    else:
        lines.append("None.")

    lines.extend(["", "## Rows", ""])
    for row in result.get("rows") or []:
        action = row.get("action")
        item = row.get("wix_item_id") or ""
        lines.append(
            f"### {row.get('slug')} — {action}"
            + (f" (`{item}`)" if item else "")
        )
        changes = row.get("changes") or []
        if changes:
            lines.append("")
            lines.append("Changes:")
            for change in changes:
                lines.append(
                    f"- `{change.get('field')}` ({change.get('kind')}): "
                    f"{json.dumps(change.get('current'), ensure_ascii=False)} -> "
                    f"{json.dumps(change.get('proposed'), ensure_ascii=False)}"
                )
        defects = row.get("defects") or []
        if defects:
            lines.append("")
            lines.append("Defects:")
            for defect in defects:
                lines.append(
                    f"- ({defect.get('kind')}) {defect.get('detail')}"
                )
        lines.append("")
    return "\n".join(lines).rstrip() + "\n"


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument(
        "--snapshot",
        default=(
            "/home/admin/susimacdonald-headless/data/snapshot/Listings.json"
        ),
        help="Path to the Listings collection snapshot JSON.",
    )
    parser.add_argument(
        "--slug", action="append", default=None,
        help="Preview only this catalog development slug (repeatable).",
    )
    parser.add_argument(
        "--remote-cache", default=None,
        help="Read the raw Listings items from this cached JSON instead of Wix.",
    )
    parser.add_argument(
        "--out-dir", default=str(ROOT / "data" / "reports"),
        help="Directory for susi-preview-<date>.json and .md.",
    )
    args = parser.parse_args(argv)

    out_dir = Path(args.out_dir)
    out_dir.mkdir(parents=True, exist_ok=True)
    stamp = datetime.now(timezone.utc).date().isoformat()

    remote_items = None
    remote_source = None
    if args.remote_cache:
        remote_items = susi_preview.load_remote_cache(args.remote_cache)
        remote_source = f"remote_cache:{args.remote_cache}"
    else:
        try:
            remote_items = susi_preview.fetch_remote_items()
            remote_source = "live_api"
            cache_path = out_dir / f"susi-remote-items-{stamp}.json"
            cache_path.write_text(
                json.dumps(remote_items, indent=2, ensure_ascii=False,
                           default=str) + "\n",
                encoding="utf-8",
            )
            print(f"wrote: {cache_path}")
        except Exception as exc:  # API unreachable: snapshot fallback
            remote_items = None
            remote_source = (
                f"snapshot_fallback:{exc.__class__.__name__}: {exc}"
            )

    conn = susi_preview.open_readonly_db(
        ROOT / "data" / "mcp_catalog.db",
    )
    try:
        result = susi_preview.preview_all(
            snapshot_path=args.snapshot,
            conn=conn,
            slugs=args.slug,
            remote_items=remote_items,
            remote_source=remote_source,
        )
    finally:
        conn.close()

    json_path = out_dir / f"susi-preview-{stamp}.json"
    md_path = out_dir / f"susi-preview-{stamp}.md"
    json_path.write_text(
        json.dumps(result, indent=2, ensure_ascii=False, default=str) + "\n",
        encoding="utf-8",
    )
    md_path.write_text(_render_markdown(result), encoding="utf-8")

    totals = result["totals"]
    print(f"rows: {totals['rows']}")
    print(f"updates: {totals['updates']}")
    print(f"creates: {totals['creates']}")
    print(f"unmatched_remote: {totals['unmatched_remote']}")
    print(f"changed_fields: {json.dumps(totals['changed_fields'], ensure_ascii=False)}")
    print(f"defects_by_kind: {json.dumps(totals['defects_by_kind'], ensure_ascii=False)}")
    print(f"remote_source: {result.get('remote_source')}")
    print(f"runtime_seconds: {result['runtime_seconds']}")
    print(f"wrote: {json_path}")
    print(f"wrote: {md_path}")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
