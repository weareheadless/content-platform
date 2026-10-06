#!/usr/bin/env python3
"""Canonical command entry point for the MCP catalog pipelines.

This dispatcher intentionally delegates to the existing scripts so there is
one discoverable interface without changing the behavior of the pipelines.
"""
from __future__ import annotations

import argparse
import subprocess
import sys
from pathlib import Path


ROOT = Path(__file__).resolve().parent


def run(script: str, args: list[str]) -> int:
    return subprocess.call([sys.executable, str(ROOT / script), *args])


def add_dev(parser: argparse.ArgumentParser, required: bool = False) -> None:
    parser.add_argument("--dev", action="append", required=required,
                        help="Development slug; repeat for multiple devs")


def main() -> int:
    parser = argparse.ArgumentParser(prog="mcp", description="MCP catalog pipelines")
    commands = parser.add_subparsers(dest="command", required=True)

    seed = commands.add_parser("seed", help="Seed developments without crawling")

    crawl = commands.add_parser("crawl", help="Seed and crawl Drive folders")
    crawl.add_argument("--dev", help="Single development slug")
    crawl.add_argument("--limit", type=int, default=None)
    crawl.add_argument("--reset", action="store_true")

    scan = commands.add_parser("scan", help="Incrementally scan the catalog")
    scan.add_argument("--once", action="store_true")
    scan.add_argument("--cycle-seconds", type=int, default=None)

    extract = commands.add_parser("extract", help="Fill missing structured extraction")
    add_dev(extract)
    extract.add_argument("--all", action="store_true")
    extract.add_argument("--limit", type=int)
    extract.add_argument("--start")
    extract.add_argument("--dry-run", action="store_true")
    extract.add_argument("--force", action="store_true")

    repair = commands.add_parser("repair", help="Repair catalog source/document issues")
    repair.add_argument("kind", choices=["clusters", "documents", "trim"])
    add_dev(repair)
    repair.add_argument("--dry-run", action="store_true")
    repair.add_argument("--skip-crawl", action="store_true")
    repair.add_argument("--override", action="append", default=[])
    repair.add_argument("--remove", action="store_true")

    locations = commands.add_parser("locations", help="Import and review development locations")
    locations_sub = locations.add_subparsers(dest="locations_command", required=True)
    import_locations = locations_sub.add_parser(
        "import-webflow", help="Import conservative Webflow coordinates into MCP"
    )
    add_dev(import_locations)
    import_locations.add_argument("--apply", action="store_true",
                                  help="Write matches to MCP (default is dry-run)")
    import_locations.add_argument("--overwrite", action="store_true",
                                  help="Overwrite existing MCP coordinates")

    reconcile = commands.add_parser(
        "reconcile", help="Reconcile legacy Drive/Webflow evidence into MCP state"
    )
    add_dev(reconcile)
    reconcile.add_argument("--apply", action="store_true",
                           help="Write unambiguous local matches; default is dry-run")
    reconcile.add_argument("--skip-source", action="store_true")
    reconcile.add_argument("--skip-webflow", action="store_true")

    audit = commands.add_parser("audit", help="Inspect catalog quality")
    audit.add_argument("kind", choices=["folders", "documents", "catalog"])
    add_dev(audit)
    audit.add_argument("--remove", action="store_true")
    audit.add_argument("--all", action="store_true")
    audit.add_argument("--content", action="store_true",
                       help="Inspect crawled Drive folders for structure/content anomalies")
    audit.add_argument("--force", action="store_true", help="Ignore folder-audit cache")

    inspect = commands.add_parser("inspect", help="Read catalog data")
    inspect.add_argument("args", nargs=argparse.REMAINDER)

    webflow = commands.add_parser("webflow", help="Publish MCP data to Webflow")
    webflow_sub = webflow.add_subparsers(dest="webflow_command", required=True)

    wf_sync = webflow_sub.add_parser("sync", help="Sync routine fields on reviewed links")
    add_dev(wf_sync)
    wf_sync.add_argument("--dry-run", action="store_true")
    wf_sync.add_argument("--skip-gmaps", action="store_true")
    wf_sync.add_argument("--confirm-publish", action="store_true",
                         help="Publish changed, already-linked listings")

    wf_update = webflow_sub.add_parser("update", help="Regenerate one reviewed listing")
    add_dev(wf_update, required=True)
    wf_update.add_argument("--dry-run", action="store_true")
    wf_update.add_argument("--confirm-publish", action="store_true",
                           help="Publish the updated listing")
    wf_update.add_argument("--no-publish", action="store_true",
                           help="Write a staged draft without publishing")

    wf_create = webflow_sub.add_parser("create", help="Create one Property Listing")
    wf_create.add_argument("--dev", required=True)
    wf_create.add_argument("--dry-run", action="store_true")
    wf_create.add_argument("--skip-images", action="store_true")
    wf_create.add_argument("--confirm-publish", action="store_true",
                           help="Publish the new listing")
    wf_create.add_argument("--no-publish", action="store_true",
                           help="Write a staged draft without publishing")

    wf_docs = webflow_sub.add_parser("sync-docs", help="Sync price-list document assets")
    add_dev(wf_docs)
    wf_docs.add_argument("--dry-run", action="store_true")
    wf_docs.add_argument("--confirm-publish", action="store_true",
                         help="Publish changed documentation items")

    wf_prices = webflow_sub.add_parser("sync-prices", help="Sync price-list URLs")
    add_dev(wf_prices)
    wf_prices.add_argument("--dry-run", action="store_true")
    wf_prices.add_argument("--confirm-publish", action="store_true",
                           help="Publish changed listings")

    reset = commands.add_parser("reset", help="Show or perform a derived-data reset")
    reset.add_argument("--yes", action="store_true")
    reset.add_argument("--keep-developments", action="store_true")

    args = parser.parse_args()

    if args.command == "seed":
        return run("crawl_basetotal_pdfs.py", ["--seed-only"])
    if args.command == "crawl":
        forwarded = []
        if args.dev:
            forwarded += ["--slug", args.dev]
        if args.limit is not None:
            forwarded += ["--limit", str(args.limit)]
        if args.reset:
            forwarded.append("--reset")
        return run("crawl_basetotal_pdfs.py", forwarded)
    if args.command == "scan":
        if args.once:
            return run("scan_mcp_updates.py", ["--once"])
        # Daemon mode is owned by the tracked scanner; the old
        # scan_mcp_updates.py loop is deprecated (would duplicate scans).
        forwarded = ["--poll-seconds", "2"]
        if args.cycle_seconds is not None:
            forwarded += ["--cycle-seconds", str(args.cycle_seconds)]
        return run("run_mcp_scanner.py", forwarded)
    if args.command == "extract":
        forwarded = []
        if args.dev:
            if len(args.dev) != 1:
                parser.error("extract accepts one --dev or --all")
            forwarded += ["--dev", args.dev[0]]
        if args.all:
            forwarded.append("--all")
        for flag in ("dry_run", "force"):
            if getattr(args, flag):
                forwarded.append("--" + flag.replace("_", "-"))
        for name in ("limit", "start"):
            value = getattr(args, name)
            if value is not None:
                forwarded += ["--" + name, str(value)]
        return run("smart_re_extract.py", forwarded)
    if args.command == "repair":
        if args.kind == "clusters":
            forwarded = []
            if args.dev:
                if len(args.dev) != 1:
                    parser.error("repair clusters accepts one --dev")
                forwarded += ["--dev", args.dev[0]]
            for flag in ("dry_run", "skip_crawl"):
                if getattr(args, flag):
                    forwarded.append("--" + flag.replace("_", "-"))
            for override in args.override:
                forwarded += ["--override", override]
            return run("fix_cluster_folders.py", forwarded)
        if args.kind == "documents":
            forwarded = []
            if args.dev:
                if len(args.dev) != 1:
                    parser.error("repair documents accepts one --dev")
                forwarded += ["--dev", args.dev[0]]
            if args.remove:
                forwarded.append("--remove")
            return run("audit_document_relevance.py", forwarded)
        return run("trim_excess_documents.py", ["--dry-run"] if args.dry_run else [])
    if args.command == "locations":
        if args.locations_command == "import-webflow":
            forwarded = []
            for dev in args.dev or []:
                forwarded += ["--dev", dev]
            if args.apply:
                forwarded.append("--apply")
            if args.overwrite:
                forwarded.append("--overwrite")
            return run("import_webflow_locations.py", forwarded)
    if args.command == "reconcile":
        forwarded = []
        for dev in args.dev or []:
            forwarded += ["--dev", dev]
        for flag in ("apply", "skip_source", "skip_webflow"):
            if getattr(args, flag):
                forwarded.append("--" + flag.replace("_", "-"))
        return run("reconcile_catalog.py", forwarded)
    if args.command == "audit":
        if args.kind == "folders":
            forwarded = []
            for dev in args.dev or []:
                forwarded += ["--dev", dev]
            for flag in ("content", "force"):
                if getattr(args, flag):
                    forwarded.append("--" + flag)
            return run("audit_drive_folders.py", forwarded)
        if args.kind == "documents":
            forwarded = []
            if args.dev:
                if len(args.dev) != 1:
                    parser.error("audit documents accepts one --dev")
                forwarded += ["--dev", args.dev[0]]
            if args.remove:
                forwarded.append("--remove")
            return run("audit_document_relevance.py", forwarded)
        forwarded = ["validate", "--all"] if args.all else ["overview"]
        return run("inspect_catalog.py", forwarded)
    if args.command == "inspect":
        return run("inspect_catalog.py", args.args)
    if args.command == "reset":
        forwarded = []
        if args.yes:
            forwarded.append("--yes")
        if args.keep_developments:
            forwarded.append("--keep-developments")
        return run("reset_catalog.py", forwarded)
    if args.command == "webflow":
        command = args.webflow_command
        forwarded = []
        if command in {"sync", "sync-docs", "sync-prices"} and args.dev:
            for dev in args.dev:
                forwarded += ["--dev", dev]
        if command in {"sync", "sync-docs", "sync-prices", "update", "create"}:
            if getattr(args, "dry_run", False):
                forwarded.append("--dry-run")
            if getattr(args, "confirm_publish", False):
                forwarded.append("--confirm-publish")
            if getattr(args, "no_publish", False):
                forwarded.append("--no-publish")
        if command == "sync":
            if args.skip_gmaps:
                forwarded.append("--skip-gmaps")
            return run("sync_webflow_lean.py", forwarded)
        if command == "update":
            forwarded = ["--dev", args.dev[0]]
            if args.dry_run:
                forwarded.append("--dry-run")
            if args.confirm_publish:
                forwarded.append("--confirm-publish")
            if args.no_publish:
                forwarded.append("--no-publish")
            return run("complete_listing_from_mcp.py", forwarded)
        if command == "create":
            forwarded = ["--dev", args.dev]
            if args.dry_run:
                forwarded.append("--dry-run")
            if args.skip_images:
                forwarded.append("--skip-images")
            if args.confirm_publish:
                forwarded.append("--confirm-publish")
            if args.no_publish:
                forwarded.append("--no-publish")
            return run("create_listing_from_mcp.py", forwarded)
        if command == "sync-docs":
            return run("sync_webflow_price_docs.py", forwarded)
        return run("sync_webflow_listing_prices.py", forwarded)
    parser.error("unknown command")
    return 2


if __name__ == "__main__":
    raise SystemExit(main())
