#!/usr/bin/env python3
"""Prepare local HTML navigation changes. No network or production mutation.

Default is a dry run. --apply changes only files in the explicitly supplied
public source directory; it neither refreshes the inventory nor releases it.
"""
import argparse
import json
from pathlib import Path
import re
import sys

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / 'reaiupdate'))
from lib.site_navigation import same_origin_navigation


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('--public', type=Path, required=True)
    parser.add_argument('--report', type=Path, required=True)
    parser.add_argument('--apply', action='store_true')
    args = parser.parse_args()
    root = args.public.resolve()
    if not (root / 'index.html').is_file():
        parser.error('--public must contain index.html')
    changed = []
    script_review = []
    for page in sorted(root.rglob('*.html')):
        if page.is_symlink():
            raise ValueError(f'Symlink refused: {page.relative_to(root)}')
        source = page.read_text(encoding='utf-8')
        updated = same_origin_navigation(source)
        if source != updated:
            changed.append(page.relative_to(root).as_posix())
            if args.apply:
                page.write_text(updated, encoding='utf-8')
        scripts = re.findall(r'<script\b[^>]*>(.*?)</script\s*>', source, re.I | re.S)
        if any(re.search(r'https?://(?:www\.)?casamigo\.net', body) for body in scripts):
            script_review.append(page.relative_to(root).as_posix())
    report = {'scope': 'local source only', 'applied': args.apply,
              'changedHtml': changed, 'scriptsRequiringReview': script_review,
              'deployed': False, 'browserAcceptance': 'not performed'}
    args.report.write_text(json.dumps(report, indent=2) + '\n')
    print(f'HTML changes: {len(changed)}; scripts needing review: {len(script_review)}; applied: {args.apply}')


if __name__ == '__main__':
    main()
