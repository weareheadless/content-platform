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
        # The tracked scanner owns the scan cycle and its observability.
        forwarded = []
        if args.once:
            forwarded.append("--once")
        else:
            forwarded += ["--poll-seconds", "2"]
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
    parser.error("unknown command")
    return 2


if __name__ == "__main__":
    raise SystemExit(main())
