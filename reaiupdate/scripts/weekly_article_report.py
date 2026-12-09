#!/usr/bin/env python3
"""The weekly article report, in one place for both callers.

`data/weekly_market_article_report.json` is what the health monitor reads: a
completion timestamp, a completion status, the editorial outcome and the reason
nothing published. The weekly lane used to write it from a bash heredoc around
the local Editorial CLI; the generation caller writes the same file from the
service's envelope. Two shapes, one report, one mapping — so the monitor cannot
tell which caller produced it, and a status cannot mean two things.

Both inputs are JSON on disk and both mappings share the same rules:

* published means the post reached `published` **and** a locale carries a
  verified receipt. A state without a receipt is not a publication;
* `held` is an editorial outcome, not an outage, and says so in `error` when the
  post itself did not;
* a non-zero exit is never swallowed: a report with `completion_status:
  "success"` exits 0, everything else exits non-zero.

Pinned release rollback: `--cli` is the legacy path and stays available for
exactly that, with the shape it always had.
"""

from __future__ import annotations

import argparse
import json
import sys
from datetime import datetime, timezone
from pathlib import Path
from typing import Any

HELD_HINT = "editorial held the post; review the artifact before publishing"


def _now() -> str:
    return datetime.now(timezone.utc).isoformat()


def _base(*, published: bool, state: str, error: str) -> dict[str, Any]:
    return {
        "completed_at": _now(),
        "completion_status": "success" if published else ("held" if state == "held" else "failed"),
        "mode": "publish",
        "state": state or "unknown",
        "editorial_outcome": "published" if published else (state or "failed"),
        "error": error or None,
    }


def from_cli_run(run: dict[str, Any], *, status: int = 0) -> tuple[dict[str, Any], int]:
    """The local CLI's post document, exactly as the heredoc mapped it."""
    state = str(run.get("state") or "")
    receipts = run.get("receipts") or []
    published = state == "published" and len(receipts) > 0
    error = ""
    if not published:
        error = str(run.get("error") or "")
        if not error:
            failed = [
                event
                for event in run.get("events") or []
                if str(event.get("type", "")).endswith("failed")
            ]
            if failed:
                error = str(failed[-1].get("data", {}).get("error") or "")[:400]
    if state == "held":
        error = error or HELD_HINT
    report = {
        **_base(published=published, state=state, error=error),
        "post_id": run.get("id"),
        "receipts": receipts,
    }
    if not published and status == 0:
        status = 1
    return report, (0 if published else status or 1)


def from_envelope(envelope: dict[str, Any], *, status: int = 0) -> tuple[dict[str, Any], int]:
    """The generation envelope: the same report plus where the evidence came from."""
    state = str(envelope.get("state") or "")
    delivery = envelope.get("delivery") or {}
    receipts = delivery.get("receipts") or []
    published = state == "published" and len(receipts) > 0
    error = "" if published else str(envelope.get("error") or "")
    if state == "held":
        error = error or HELD_HINT
    source = envelope.get("evidenceSource") or {}
    evidence = envelope.get("evidence") or {}
    report = {
        **_base(published=published, state=state, error=error),
        "post_id": envelope.get("requestId"),
        "outcome": envelope.get("outcome"),
        "receipts": receipts,
        "delivery": delivery.get("state"),
        "evidence": evidence.get("status"),
        # The composition the article was written from. A published URL whose
        # manifest cannot be named is a claim nobody can re-check.
        "manifest_hash": source.get("hash") or None,
        "manifest_id": source.get("id") or None,
        "manifest_pins": source.get("pins") or None,
        "manifest_gaps": source.get("gaps") or None,
    }
    if not published and status == 0:
        status = 1
    return report, (0 if published else status or 1)


def _read(path: Path) -> dict[str, Any]:
    try:
        payload = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, json.JSONDecodeError):
        return {}
    return payload if isinstance(payload, dict) else {}


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    which = parser.add_mutually_exclusive_group(required=True)
    which.add_argument("--envelope", type=Path, help="GET /v1/generations/{id} body")
    which.add_argument("--cli", type=Path, help="legacy `editorial run` post document")
    parser.add_argument("--status", type=int, default=0, help="the caller's exit status")
    parser.add_argument("--report", type=Path, required=True)
    args = parser.parse_args(argv)

    if args.envelope:
        report, status = from_envelope(_read(args.envelope), status=args.status)
    else:
        report, status = from_cli_run(_read(args.cli), status=args.status)

    args.report.parent.mkdir(parents=True, exist_ok=True)
    args.report.write_text(
        json.dumps(report, ensure_ascii=False, indent=2, default=str) + "\n",
        encoding="utf-8",
    )
    print(
        f"weekly article: {report['completion_status']}"
        f" | state: {report['state']}"
        f" | post: {report['post_id']}"
        + (f" | manifest: {report.get('manifest_hash')}" if report.get("manifest_hash") else "")
    )
    if report.get("error"):
        print(f"error: {report['error']}", file=sys.stderr)
    print(f"report: {args.report}")
    return status


if __name__ == "__main__":
    raise SystemExit(main())
