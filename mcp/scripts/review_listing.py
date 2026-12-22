#!/usr/bin/env python3
"""Review one listing with the evidence-backed reviewer.

Default is a dry read: build the packet, print what the reviewer would see, and
call nothing. `--run` asks the model and prints the validated decision without
storing it. `--apply` stores it.

This is not a catalogue-wide command. Run it on named developments; a full
shadow run needs the authorization and the sampling described in
`docs/listing-pipeline-production-plan.md` (WP2).

Usage:
    python scripts/review_listing.py --dev maia
    python scripts/review_listing.py --dev maia --run
    python scripts/review_listing.py --dev maia --apply
    python scripts/review_listing.py --dev maia --state
"""
from __future__ import annotations

import argparse
import json
import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

from mcp_server import listing_review, operations_service  # noqa: E402


def _print_packet(packet: dict) -> None:
    typed = packet.get("typed_facts") or {}
    geography = packet.get("geography") or {}
    print(f"# {packet['name']} ({packet['dev_slug']})")
    print(f"- input: {packet['input_hash'][:16]}…  review: {packet['review_version']}")
    print(f"- documents: {len(packet.get('documents') or [])}")
    print(f"- price: {typed.get('price_status')} ({typed.get('price', {}).get('basis')})")
    print(f"- city: {geography.get('city', {}).get('label') or geography.get('city', {}).get('status')}")
    neighbourhood = geography.get("neighbourhood") or {}
    print(f"- neighbourhood: {neighbourhood.get('label') or neighbourhood.get('status')}")
    if geography.get("issues"):
        print(f"- geography issues: {', '.join(geography['issues'])}")
    for conflict in typed.get("conflicts") or []:
        print(f"- conflict {conflict['field']}: {conflict['status']} {conflict['values']}")
    for issue in typed.get("area_issues") or []:
        print(f"- area {issue['code']}: {issue['detail']}")
    if (typed.get("delivery") or {}).get("planned_in_past"):
        print("- delivery: planned in the past, no completion evidence")
    for gate in packet.get("gates") or []:
        print(f"- gate {gate['code']}: {gate.get('message')}")


def _print_decision(result: dict) -> None:
    decision = result.get("decision")
    payload = result.get("payload") or {}
    print(f"decision: {decision}" + (" (reused)" if result.get("reused") else ""))
    if payload.get("reason"):
        print(f"reason: {payload['reason']}")
    for field in payload.get("fields") or []:
        line = f"  {field['action']}: {field['name']}"
        if field.get("reason_code"):
            line += f" ({field['reason_code']})"
        if field.get("value") is not None:
            line += f" = {field['value']!r}"
        print(line)
        evidence = field.get("evidence") or {}
        if evidence.get("quote"):
            print(f"    quote: {evidence['quote'][:120]}")
    for request in payload.get("evidence_requests") or []:
        print(f"  needs: {request}")
    for conflict in payload.get("conflicts") or []:
        print(f"  conflict {conflict['field']}: {conflict['resolution']}")


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--dev", action="append", required=True,
                        help="development slug (repeatable)")
    parser.add_argument("--run", action="store_true",
                        help="ask the model; do not store the decision")
    parser.add_argument("--apply", action="store_true",
                        help="ask the model and store the decision")
    parser.add_argument("--apply-readings", action="store_true",
                        help="store the decision and its corrected values as readings")
    parser.add_argument("--state", action="store_true",
                        help="show the latest stored decision")
    parser.add_argument("--json", type=Path, default=None)
    args = parser.parse_args(argv)

    output = {}
    for slug in args.dev:
        if args.state:
            state = listing_review.review_state(slug)
            print(f"# {slug}: {json.dumps(state, ensure_ascii=False)}")
            output[slug] = state
            continue
        try:
            if args.run or args.apply or args.apply_readings:
                result = listing_review.review_listing(
                    slug, apply=args.apply, apply_readings=args.apply_readings,
                )
                _print_decision(result)
                output[slug] = result
            else:
                # §3d S9: the reviewer previews the publishable candidate, the
                # same payload `assert_publishable` will check.
                packet = listing_review.build_packet(
                    slug,
                    payload=operations_service.build_mcp_generated_payload(slug),
                )
                _print_packet(packet)
                output[slug] = packet
        except listing_review.ReviewInvalid as exc:
            print(f"# {slug}: invalid review", file=sys.stderr)
            for error in exc.errors:
                print(f"  - {error}", file=sys.stderr)
            return 2
        except listing_review.ReviewUnavailable as exc:
            print(f"# {slug}: review unavailable: {exc}", file=sys.stderr)
            return 3

    if args.json:
        args.json.write_text(
            json.dumps(output, indent=2, ensure_ascii=False) + "\n", encoding="utf-8",
        )
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
