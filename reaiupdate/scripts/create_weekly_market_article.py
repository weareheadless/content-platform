#!/usr/bin/env python3
"""Preview, save, or explicitly publish an editorial-first Wix Blog analysis/update."""
from __future__ import annotations

import argparse
import json
from pathlib import Path
import sys
from datetime import datetime, timezone

REPO_ROOT = Path(__file__).resolve().parents[1]
if str(REPO_ROOT.parent) not in sys.path:
    sys.path.insert(0, str(REPO_ROOT.parent))
MCP_ROOT = Path("/MCP")
if MCP_ROOT.exists() and str(MCP_ROOT) not in sys.path:
    sys.path.insert(0, str(MCP_ROOT))

from REAIupdate.wix_blog.editorial import (  # noqa: E402
    DEFAULT_REPORT_PATH,
    WeeklyArticleError,
    run_weekly_article,
)


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--data-dir", type=Path, default=REPO_ROOT / "data")
    write_mode = parser.add_mutually_exclusive_group()
    write_mode.add_argument("--save-draft", action="store_true",
                             help="Save a reviewable Wix Blog draft; this does not publish it")
    write_mode.add_argument("--publish", action="store_true",
                             help="Explicitly publish a new post or reviewed update to Wix Blog")
    parser.add_argument("--update-post-id",
                        help="Explicit Wix Blog post GUID to refresh after source/target validation")
    parser.add_argument("--update-draft-id",
                        help="Explicit unpublished Wix Blog draft GUID to refresh and optionally publish")
    parser.add_argument("--report", type=Path, default=DEFAULT_REPORT_PATH,
                        help="Persist a report without service secrets")
    parser.add_argument("--show-content", action="store_true",
                        help="Include the full article JSON in stdout/report")
    parser.add_argument("--keyword-poll-seconds", type=int, default=2)
    parser.add_argument("--keyword-timeout-seconds", type=int, default=180)
    args = parser.parse_args(argv)

    try:
        result = run_weekly_article(
            data_dir=args.data_dir,
            publish=args.publish,
            save_draft=args.save_draft,
            update_post_id=args.update_post_id,
            update_draft_id=args.update_draft_id,
            poll_interval=max(1, min(args.keyword_poll_seconds, 15)),
            poll_timeout=max(30, min(args.keyword_timeout_seconds, 600)),
        )
        report = {
            "completed_at": datetime.now(timezone.utc).isoformat(),
            "completion_status": "success",
            "mode": "publish" if args.publish else "save_draft" if args.save_draft else "preview",
            "editorial_outcome": result.get("status"),
            **{key: value for key, value in result.items() if key != "draft_preview"},
        }
        if args.show_content and "article" in result:
            report["article"] = result["article"]
            report["draft_preview"] = result["draft_preview"]
        elif "article" in report:
            article = report["article"]
            report["article"] = {key: article[key] for key in (
                "title", "excerpt", "meta_title", "meta_description", "update_note", "primary_keyword",
                "related_keywords",
            )}
        status = 0
    except Exception as exc:
        report = {
            "completed_at": datetime.now(timezone.utc).isoformat(),
            "completion_status": "blocked" if isinstance(exc, WeeklyArticleError) else "failed",
            "mode": "publish" if args.publish else "save_draft" if args.save_draft else "preview",
            "error": str(exc) if isinstance(exc, WeeklyArticleError)
                     else f"{type(exc).__name__}: article pipeline failed",
        }
        status = 2
    payload = json.dumps(report, ensure_ascii=False, indent=2, sort_keys=True)
    print(payload)
    args.report.parent.mkdir(parents=True, exist_ok=True)
    args.report.write_text(payload + "\n", encoding="utf-8")
    return status


if __name__ == "__main__":
    raise SystemExit(main())
