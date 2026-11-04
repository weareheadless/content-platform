"""Command line entry point.

    python -m mcp_server.hubspot_newsletter inspect --email-id <id>
    python -m mcp_server.hubspot_newsletter compose            # dry run, no HubSpot writes
    python -m mcp_server.hubspot_newsletter create --dry-run   # compose + validate only
    python -m mcp_server.hubspot_newsletter create             # create the draft
"""

from __future__ import annotations

import argparse
import json
import logging
from pathlib import Path

from . import inspector, service
from .config import Settings, load_mapping


def _cmd_inspect(args) -> int:
    settings = Settings.from_env()
    report = inspector.inspect_email(
        settings, args.email_id,
        snapshot_path=Path(args.snapshot) if args.snapshot else None)
    print(json.dumps(report, indent=2) if args.json else inspector.describe(report))
    return 0


def _cmd_compose(args) -> int:
    settings = Settings.from_env()
    newsletter, warnings = service.compose_newsletter(settings=settings)
    print(json.dumps(service.preview_summary(newsletter), indent=2))
    if warnings:
        print("\nwarnings:")
        for warning in warnings:
            print(f"  - {warning}")
    if args.html:
        Path(args.html).write_text(service.html_preview(newsletter))
        print(f"\nfragments written to {args.html}")
    return 0


def _cmd_create(args) -> int:
    settings = Settings.from_env()
    if args.dry_run:
        newsletter, warnings = service.compose_newsletter(settings=settings)
        newsletter.check_capacity(listing_slots=settings.listing_slots,
                                  article_slots=settings.article_slots)
        load_mapping(settings)  # fails now if the mapping file is missing
        settings.require_master()
        settings.require_token()
        print(json.dumps({"dry_run": True,
                          "would_create": service.preview_summary(newsletter),
                          "warnings": warnings}, indent=2))
        return 0
    if args.options > 1:
        results = service.create_options(args.options, settings=settings)
        print(json.dumps([r.as_dict() for r in results], indent=2))
        return 0
    result = service.create_draft(settings=settings, force=args.force)
    print(json.dumps(result.as_dict(), indent=2))
    return 0


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(prog="mcp_server.hubspot_newsletter",
                                     description=__doc__)
    parser.add_argument("-v", "--verbose", action="store_true")
    sub = parser.add_subparsers(dest="command", required=True)

    p_inspect = sub.add_parser("inspect", help="print a module inventory")
    p_inspect.add_argument("--email-id", required=True)
    p_inspect.add_argument("--snapshot", default=None)
    p_inspect.add_argument("--json", action="store_true")
    p_inspect.set_defaults(func=_cmd_inspect)

    p_compose = sub.add_parser("compose", help="build a newsletter without touching HubSpot")
    p_compose.add_argument("--html", default=None)
    p_compose.set_defaults(func=_cmd_compose)

    p_create = sub.add_parser("create", help="create the HubSpot draft")
    p_create.add_argument("--dry-run", action="store_true")
    p_create.add_argument("--options", type=int, default=1,
                          help="compose N independent drafts to choose between")
    p_create.add_argument("--force", action="store_true",
                          help="explicitly repopulate an already-verified draft")
    p_create.set_defaults(func=_cmd_create)

    args = parser.parse_args(argv)
    logging.basicConfig(level=logging.DEBUG if args.verbose else logging.INFO,
                        format="%(levelname)s %(name)s %(message)s")
    return args.func(args)


if __name__ == "__main__":
    raise SystemExit(main())
