#!/usr/bin/env python3
"""Read-only catalog goal checks; writes data/reports/catalog_checks_<date>.*."""
from __future__ import annotations

import argparse
import json
import sqlite3
import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

from mcp_server import config, llm_chain  # noqa: E402

# The checks are read-only and must never reach a model.
def _forbid_model_call(*args, **kwargs):
    raise RuntimeError("catalog_checks must not call a model")


llm_chain.chat = _forbid_model_call

from mcp_server import catalog_checks  # noqa: E402


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--db", default=str(config.CATALOG_DB),
                        help="catalog sqlite path (opened read-only)")
    parser.add_argument("--now", default=None,
                        help="override UTC timestamp for deterministic reports")
    parser.add_argument("--cap", type=float, default=None,
                        help="override MCP_DAILY_MODEL_CAP_USD")
    args = parser.parse_args(argv)

    db_path = Path(args.db).resolve()
    conn = sqlite3.connect(f"file:{db_path}?mode=ro", uri=True)
    conn.row_factory = sqlite3.Row
    conn.execute("PRAGMA query_only=ON")
    try:
        report = catalog_checks.run_checks(conn, now=args.now, cap=args.cap)
    finally:
        conn.close()

    reports_dir = Path(config.DATA_DIR) / "reports"
    reports_dir.mkdir(parents=True, exist_ok=True)
    stem = f"catalog_checks_{report['date']}"
    json_path = reports_dir / f"{stem}.json"
    md_path = reports_dir / f"{stem}.md"
    json_path.write_text(
        json.dumps(report, indent=2, ensure_ascii=False) + "\n",
        encoding="utf-8",
    )
    md_path.write_text(catalog_checks.render_markdown(report), encoding="utf-8")
    print(report["summary_line"])
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
