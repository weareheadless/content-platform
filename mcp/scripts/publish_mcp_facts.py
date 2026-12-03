# -*- coding: utf-8 -*-
"""Publish approved MCP facts so consumers stop extracting on read.

`docs/listing-content-architecture.md` §5.7: a consumer read returns the approved
publication or says it cannot; it never extracts. That boundary is only safe once
the facts the catalog already has are published, so this is the step that closes
the gap — not a new pipeline, just the existing publication path run over the
developments that need it.

It publishes only what already passes the MCP validation. A development missing a
price, images or a description is *not* published: it is reported with its
blockers, because publishing an incomplete listing hides a content problem behind
a green receipt.

Usage:
    python scripts/publish_mcp_facts.py                 # report
    python scripts/publish_mcp_facts.py --apply
    python scripts/publish_mcp_facts.py --dev jade --apply
"""
from __future__ import annotations

import argparse
import collections
import json
import logging
import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

from mcp_server import db, operations_service  # noqa: E402

logging.basicConfig(level=logging.INFO, format="%(asctime)s %(levelname)s %(message)s")
log = logging.getLogger("publish_mcp_facts")


def analyse(devs: list[dict]) -> dict:
    """Group developments by whether their facts are publishable today."""
    ready, blocked, already = [], [], []
    for dev in devs:
        slug = dev["slug"]
        if db.get_latest_publication_revision(slug, "mcp"):
            already.append(slug)
            continue
        try:
            preflight = operations_service.listing_publication_preflight(slug)
        except Exception as exc:  # noqa: BLE001 - report and continue the batch
            blocked.append((slug, [type(exc).__name__]))
            continue
        codes = [b.get("code") for b
                 in (preflight.get("mcp_validation") or {}).get("blockers") or []]
        if codes:
            blocked.append((slug, codes))
        else:
            ready.append(slug)
    return {"ready": ready, "blocked": blocked, "already": already}


def publish(slug: str, *, actor: str) -> dict:
    """Freeze the current facts as an approved revision, exactly as a draft does."""
    draft = operations_service.generate_mcp_draft(slug, actor=actor)
    validation = draft.get("validation") or {}
    if not validation.get("valid"):
        raise RuntimeError(
            "draft is not valid: "
            + ", ".join(b.get("code", "?") for b in validation.get("blockers") or [])
        )
    job = {"dev_slug": slug, "id": None, "requested_by": actor,
           "progress_json": json.dumps({"draft_id": draft["id"],
                                        "revision": draft["revision"],
                                        "content_hash": draft["content_hash"]})}
    return operations_service.complete_mcp_publication(job)


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    parser.add_argument("--dev", action="append", metavar="SLUG")
    parser.add_argument("--apply", action="store_true")
    parser.add_argument("--limit", type=int, default=0)
    args = parser.parse_args()

    if args.dev:
        devs = []
        for slug in args.dev:
            dev = db.get_development(slug)
            if not dev:
                raise SystemExit(f"unknown development: {slug}")
            devs.append(dev)
    else:
        devs = [d for d in db.list_developments(limit=args.limit or 100_000)
                if d.get("lifecycle_state") == "active"]

    result = analyse(devs)
    codes = collections.Counter(
        code for _, blockers in result["blocked"] for code in blockers
    )
    print(f"active developments      : {len(devs)}")
    print(f"  already published      : {len(result['already'])}")
    print(f"  publishable now        : {len(result['ready'])}")
    print(f"  blocked on content     : {len(result['blocked'])}")
    if codes:
        print()
        print("why the blocked ones cannot publish:")
        for code, count in codes.most_common():
            print(f"  {code:28s} {count:5d}")

    if not args.apply:
        for slug in result["ready"][:10]:
            print(f"  would publish: {slug}")
        print("\ndry run; re-run with --apply to publish")
        return 0

    ok, failed = 0, 0
    for slug in result["ready"]:
        try:
            published = publish(slug, actor="publish-mcp-facts")
            ok += 1
            log.info("published %-30s revision=%s",
                     slug, (published.get("publication_revision") or {}).get("id"))
        except Exception as exc:  # noqa: BLE001 - one failure must not stop the batch
            failed += 1
            log.error("failed %s: %s", slug, exc)
    print(f"\npublished {ok}, failed {failed}")
    return 0 if failed == 0 else 1


if __name__ == "__main__":
    raise SystemExit(main())
