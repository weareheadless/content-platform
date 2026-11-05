#!/usr/bin/env python3
"""Index the Spanish routes the presentation actually has.

`locale-links.js` rewrites an internal link only when its Spanish counterpart
exists, so the browser needs the list. Deriving it from the committed files
means the index cannot drift from the site: re-run this whenever Spanish pages
are added.

Writes `public/assets/casamigo/locale-routes.json`.
"""
from __future__ import annotations

import argparse
import json
from pathlib import Path

PUBLIC = Path('/SOCIAL/site-agent-api/websites/casamigo/site/public')
ES = PUBLIC / 'es'
OUTPUT = PUBLIC / 'assets/casamigo/locale-routes.json'


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('--apply', action='store_true')
    args = parser.parse_args()
    routes = sorted({'/' + page.relative_to(PUBLIC).parent.as_posix() for page in ES.rglob('index.html')})
    payload = {'locale': 'es', 'prefix': '/es', 'routes': routes}
    text = json.dumps(payload, separators=(',', ':')) + '\n'
    previous = OUTPUT.read_text() if OUTPUT.is_file() else ''
    changed = previous != text
    if args.apply and changed:
        OUTPUT.parent.mkdir(parents=True, exist_ok=True)
        OUTPUT.write_text(text)
    print(json.dumps({'routes': len(routes), 'bytes': len(text), 'changed': changed, 'applied': args.apply}, indent=2))
    return 0


if __name__ == '__main__':
    raise SystemExit(main())
