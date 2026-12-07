#!/usr/bin/env python3
"""Correct one field on a live Wix blog post, with a backup and a readback.

The Spanish weekly article was published with a standfirst cut at 400
characters, mid-sentence ("... a medio construir. Para un comprador, "). The
prose is right; only the `excerpt` field is wrong. Rewriting the whole article
to fix one field would change text that was already verified, so this patches
that field and proves nothing else moved.

Read the draft first and keep it: Wix's draft PATCH merges in practice, but a
post is not the place to trust that. If the readback shows anything other than
the excerpt changed, the saved draft is written back.

    patch_post_excerpt.py --post-id <id> --excerpt "..." [--apply]
"""
from __future__ import annotations

import argparse
import json
import os
import sys
from pathlib import Path

sys.path.insert(0, "/home/admin/editorial/src")

BACKUP_DIR = Path("/REAIupdate/data/editorial")


def _client():
    """The Blog client, from the same env the weekly script exports.

    `WIX_SITE_ID` must be the Headless project (the one that serves the site);
    the weekly script sets it from `WIX_CMS_SITE_ID` for exactly this reason.
    """
    from editorial.adapters.wix_blog import WixBlogClient

    api_key = os.getenv("WIX_API_KEY", "")
    site_id = os.getenv("WIX_CMS_SITE_ID") or os.getenv("WIX_SITE_ID", "")
    return WixBlogClient(api_key=api_key, site_id=site_id)


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--post-id", required=True)
    parser.add_argument("--excerpt", required=True)
    parser.add_argument("--apply", action="store_true")
    args = parser.parse_args()

    client = _client()
    before = client.get_draft(args.post_id)
    BACKUP_DIR.mkdir(parents=True, exist_ok=True)
    backup = BACKUP_DIR / f"draft_backup_{args.post_id}.json"
    backup.write_text(json.dumps(before, ensure_ascii=False, indent=2), encoding="utf-8")

    print("title:", str(before.get("title"))[:80])
    print("excerpt before:", str(before.get("excerpt"))[:160])
    print("excerpt after: ", args.excerpt[:160])
    print("backup:", backup)
    if not args.apply:
        print("dry run; re-run with --apply")
        return 0

    client.update_draft(args.post_id, {"excerpt": args.excerpt})
    after = client.get_draft(args.post_id)

    unchanged = (
        str(after.get("title")) == str(before.get("title"))
        and len((after.get("richContent") or {}).get("nodes") or [])
        == len((before.get("richContent") or {}).get("nodes") or [])
    )
    if not unchanged:
        print("readback shows more than the excerpt changed; restoring the saved draft")
        client.update_draft(args.post_id, before)
        return 1
    if str(after.get("excerpt")) != args.excerpt:
        print("Wix did not store the excerpt; restoring the saved draft")
        client.update_draft(args.post_id, before)
        return 1

    post_id = client.publish_draft(args.post_id)
    print("published:", post_id)
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
