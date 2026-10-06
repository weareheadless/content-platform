#!/usr/bin/env python3
"""Publish the shared editorial reading layer and live-context browser script.

The assets are served from the existing ``/assets/`` static location:

    https://static.casamigo.net/assets/blog-data/reading-layer.css
    https://static.casamigo.net/assets/blog-data/live-context.js

The CSS keeps its extension so nginx sends the stylesheet MIME type through the
existing ``/assets/`` location. Versioned copies make cache-busting and rollback
explicit; the deployment output includes their content hashes.
"""

from __future__ import annotations

import argparse
import hashlib
import sys
from pathlib import Path


REPO_ROOT = Path(__file__).resolve().parent.parent
CSS_SOURCE = REPO_ROOT / "templates" / "blog_article.css"
JS_SOURCE = REPO_ROOT / "templates" / "blog_article_live.js"
DEFAULT_DEST = Path("/mnt/storage/reai_assets/blog-data")
CSS_FILENAME = "reading-layer.css"
JS_FILENAME = "live-context.js"
# The published Webflow head currently contains an older versioned pair in
# addition to the stable assets. Keep those URLs as compatibility aliases so
# a head-code edit is not required just to roll out a safe visual correction.
COMPAT_CSS_FILENAMES = ("blog-article-reading-layer.4968847a43.css",)
COMPAT_JS_FILENAMES = ("blog-article-live.dafbfeb67c.js",)
START = "/* BEGIN BLOG ARTICLE READING LAYER */"
END = "/* END BLOG ARTICLE READING LAYER */"


def extract_css(source: Path = CSS_SOURCE) -> str:
    text = source.read_text(encoding="utf-8")
    start = text.find(START)
    end = text.find(END, start)
    if start < 0 or end < 0:
        raise SystemExit(f"blog reading-layer markers not found in {source}")
    return text[start : end + len(END)] + "\n"


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--dest", type=Path, default=DEFAULT_DEST)
    parser.add_argument("--check", action="store_true")
    args = parser.parse_args()

    css = extract_css()
    js = JS_SOURCE.read_text(encoding="utf-8")
    css_digest = hashlib.sha256(css.encode("utf-8")).hexdigest()[:10]
    js_digest = hashlib.sha256(js.encode("utf-8")).hexdigest()[:10]
    stable_css = args.dest / CSS_FILENAME
    stable_js = args.dest / JS_FILENAME
    versioned_css = args.dest / f"blog-article-reading-layer.{css_digest}.css"
    versioned_js = args.dest / f"blog-article-live.{js_digest}.js"

    if args.check:
        if not stable_css.exists() or not stable_js.exists():
            print(f"MISSING {stable_css if not stable_css.exists() else stable_js}")
            return 1
        if stable_css.read_text(encoding="utf-8") != css:
            print(f"STALE {stable_css} (repo {css_digest})")
            return 1
        if stable_js.read_text(encoding="utf-8") != js:
            print(f"STALE {stable_js} (repo {js_digest})")
            return 1
        for filename in COMPAT_CSS_FILENAMES:
            path = args.dest / filename
            if not path.exists() or path.read_text(encoding="utf-8") != css:
                print(f"STALE {path} (repo {css_digest})")
                return 1
        for filename in COMPAT_JS_FILENAMES:
            path = args.dest / filename
            if not path.exists() or path.read_text(encoding="utf-8") != js:
                print(f"STALE {path} (repo {js_digest})")
                return 1
        print(f"OK {stable_css} ({css_digest}); {stable_js} ({js_digest})")
        return 0

    args.dest.mkdir(parents=True, exist_ok=True)
    stable_css.write_text(css, encoding="utf-8")
    stable_js.write_text(js, encoding="utf-8")
    versioned_css.write_text(css, encoding="utf-8")
    versioned_js.write_text(js, encoding="utf-8")
    for filename in COMPAT_CSS_FILENAMES:
        (args.dest / filename).write_text(css, encoding="utf-8")
    for filename in COMPAT_JS_FILENAMES:
        (args.dest / filename).write_text(js, encoding="utf-8")
    print(
        f"published {stable_css.name} and {versioned_css.name} ({css_digest}); "
        f"{stable_js.name} and {versioned_js.name} ({js_digest}); "
        f"compatibility aliases: {len(COMPAT_CSS_FILENAMES)} CSS, "
        f"{len(COMPAT_JS_FILENAMES)} JS"
    )
    return 0


if __name__ == "__main__":
    sys.exit(main())
