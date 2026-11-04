#!/usr/bin/env python3
"""Copy the exported Webflow HTML into a static-site repository's public/.

Keeps the original URL paths so the headless site serves the same routes.
Reserved platform paths are skipped, and /mcp/* is dropped because those
generated development cards are being retired from the public site.
"""
from __future__ import annotations

import argparse
import json
import shutil
from pathlib import Path

RESERVED = {"admin", "api", "_next", "mail", "blog", "_helloada"}
SKIP_PREFIXES = ("/mcp", "/es/mcp")


def retired_path(path: str) -> bool:
    return any(path == prefix or path.startswith(prefix + "/") for prefix in SKIP_PREFIXES)


def main() -> int:
    parser = argparse.ArgumentParser()
    parser.add_argument("--export", required=True)
    parser.add_argument("--public", required=True)
    parser.add_argument("--limit", type=int, default=0)
    args = parser.parse_args()

    export = Path(args.export).resolve()
    public = Path(args.public).resolve()
    html_root = export / "html"
    if not (html_root / "index.html").is_file():
        raise SystemExit(f"export has no index.html: {html_root}")

    copied, skipped = 0, []
    for source in sorted(html_root.rglob("*")):
        if not source.is_file():
            continue
        relative = "/" + source.relative_to(html_root).as_posix()
        first = relative.split("/")[1] if len(relative.split("/")) > 1 else ""
        if first in RESERVED:
            skipped.append(relative)
            continue
        if retired_path(relative):
            skipped.append(relative)
            continue
        target = public / relative.lstrip("/")
        target.parent.mkdir(parents=True, exist_ok=True)
        shutil.copyfile(source, target)
        copied += 1
        if args.limit and copied >= args.limit:
            break

    (public / ".casamigo-import.json").write_text(json.dumps({
        "source": str(export),
        "copied": copied,
        "skipped": len(skipped),
        "skippedSample": skipped[:10],
    }, indent=2) + "\n")
    print(f"copied {copied} pages, skipped {len(skipped)}")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
