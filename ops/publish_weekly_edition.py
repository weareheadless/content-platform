#!/usr/bin/env python3
"""Promote a staged weekly edition to the public surface after publication.

The weekly generator stages one bilingual Payload draft and writes the edition
to a staging dataset. Nothing reaches `/weekly-brief/` until the owner publishes
that exact post in both locales; this command verifies that with the workspace
API and only then writes the public dataset with `published: true`.

It never publishes anything itself, and it refuses a partially translated or
half-published edition. Dry run by default.
"""
from __future__ import annotations

import argparse
import json
import sys
import urllib.error
import urllib.parse
import urllib.request
from pathlib import Path

ROOT = Path('/srv/content-platform')
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

from reaiupdate.lib import site_publish  # noqa: E402

BASE = 'https://helloada-casamigo.weareheadless.workers.dev'
TENANT_ENV = Path('/SOCIAL/site-agent-api/websites/casamigo/tenant.env')


def token() -> str:
    for line in TENANT_ENV.read_text().splitlines():
        if line.startswith('PROVISIONED_CASAMIGO_TOKEN='):
            return line.split('=', 1)[1].strip().strip('"')
    raise SystemExit('tenant token is missing')


def call(path: str, bearer: str) -> tuple[int, dict]:
    request = urllib.request.Request(BASE + path, headers={
        'Authorization': 'Bearer ' + bearer, 'Accept': 'application/json',
        'User-Agent': 'Casamigo-Weekly-Publish/1.0',
    })
    try:
        with urllib.request.urlopen(request, timeout=120) as response:
            return response.status, json.load(response)
    except urllib.error.HTTPError as error:
        try:
            return error.code, json.loads(error.read().decode())
        except (ValueError, UnicodeError):
            return error.code, {'message': f'HTTP {error.code}'}
    except (TimeoutError, OSError) as error:
        return 0, {'message': type(error).__name__}


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('--apply', action='store_true')
    parser.add_argument('--output', type=Path, required=True)
    args = parser.parse_args()
    staged = site_publish.read_dataset('weekly-report-staged') or {}
    receipt: dict = {'slug': (staged.get('en') or {}).get('slug'), 'checks': {}, 'applied': args.apply,
                     'problems': []}
    for locale in ('en', 'es'):
        edition = staged.get(locale) or {}
        if not edition.get('html') or not edition.get('title'):
            receipt['problems'].append(f'staged {locale} edition is incomplete')
        if edition.get('translated') is not True:
            receipt['problems'].append(f'staged {locale} edition is not translated')
    document_id = (staged.get('en') or {}).get('payloadDocumentId')
    if not document_id:
        receipt['problems'].append('staged edition has no Payload document identity')
    if receipt['problems']:
        args.output.write_text(json.dumps(receipt, indent=2) + '\n')
        print(json.dumps(receipt, indent=2))
        return 1

    bearer = token()
    for locale in ('en', 'es'):
        query = urllib.parse.urlencode({'collection': 'posts', 'locale': locale,
                                        'id': document_id, 'draft': 'false'})
        status, live = call('/api/workspace/content?' + query, bearer)
        document = (live or {}).get('document') or {}
        receipt['checks'][locale] = {'status': status, 'documentStatus': document.get('_status'),
                                     'slug': document.get('slug')}
        if status != 200:
            receipt['problems'].append(f'cannot read the live {locale} article: HTTP {status}')
        elif document.get('_status') != 'published':
            receipt['problems'].append(f'the {locale} article is not published')
        elif document.get('slug') != receipt['slug']:
            receipt['problems'].append(f'the live {locale} slug differs from the staged edition')

    if receipt['problems']:
        args.output.write_text(json.dumps(receipt, indent=2) + '\n')
        print(json.dumps(receipt, indent=2))
        return 1

    if args.apply:
        for locale in ('en', 'es'):
            site_publish.write_localized_dataset('weekly-report', locale, {
                **{key: value for key, value in (staged.get(locale) or {}).items()},
                'published': True,
            })
        stored = site_publish.read_dataset('weekly-report') or {}
        for locale in ('en', 'es'):
            if (stored.get(locale) or {}).get('published') is not True:
                receipt['problems'].append(f'the public {locale} edition was not written')
        receipt['state'] = 'published' if not receipt['problems'] else 'blocked'
    else:
        receipt['state'] = 'verified'
    args.output.write_text(json.dumps(receipt, indent=2) + '\n')
    print(json.dumps({k: receipt[k] for k in ('slug', 'checks', 'problems', 'state')}, indent=2))
    return 1 if receipt['problems'] else 0


if __name__ == '__main__':
    raise SystemExit(main())
