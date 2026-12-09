# The weekly article lane

The weekly Susi article is the first lane moved onto the shared editorial
service (plan stage P3). `bin/run_editorial_weekly.sh` is the caller, its cron
entry is unchanged, and it no longer runs the local Editorial CLI to draft or
publish anything.

```
research refreshes the city packets          (unchanged, runs before this)
        │
        ▼
build_editorial_brief.py → data/editorial/weekly_brief.json   the assignment
        │
        ▼
POST /v1/manifests at the evidence provider                  one pinned manifest
        │  digest pinned into the brief; the brief's 12 URLs are dropped
        ▼
POST /v1/generations  →  poll GET /v1/generations/{id}       the service writes
        │
        ▼
data/editorial/weekly_run.json → data/weekly_market_article_report.json
```

Delivery is the service's: its `wix_blog` adapter renders the artifact, writes
one post per locale, reads each back and reports a receipt against the artifact
hash. This script never touches the site, and it never publishes on its own.

## Three modes

| Command | What it does | Cost |
|---|---|---|
| `run_editorial_weekly.sh` | compose, pin, generate, poll, write the report | one article, published |
| `run_editorial_weekly.sh --preflight` | compose, pin, write the brief it *would* send, print the digest, pins and gaps, stop before `POST /v1/generations` | nothing: no generation, no publish |
| `run_editorial_weekly.sh --legacy-cli` | the previous local-CLI invocation, unchanged, for rollback | one article, published |

`--tenant <id>` and `--project <id>` address a disposable assignment without a
second lane; they are request parameters, not configuration. A disposable run
also passes `--destination-adapter filesystem` (through
`run_editorial_generation.py`) so its "publish" lands in the service's artifact
directory and nothing reaches Wix.

## Where the evidence comes from

The brief carries `evidence.manifest_hash` and no longer carries
`source_urls`. The service reads that manifest at the evidence provider and
drafts from its passages: one source per `sourceId`, with the URL, title,
`fetched_at`, `contentHash` and the passage quote as the text a claim may quote.
A manifest that quotes no passage adds no source.

Three consequences worth knowing before reading a run:

- **A brief may not name both.** A pinned manifest and its own URLs is refused
  by the service (422), because the two say different things about what the
  piece may quote. The lane drops the URLs when it pins, and reports how many it
  dropped.
- **A manifest with no passages holds the post as `needs_input`.** For a tenant
  with no crawl and no finished research run the manifest composes with
  `crawl_unavailable` and `research_unavailable`; there is no evidence to write
  from, and the lane says so instead of writing from nothing.
- **A manifest that cannot be read fails the post with its code**
  (`evidence_timeout`, `evidence_refused`, `evidence_bad_response`,
  `evidence_not_found`), never as an empty evidence set. The report's `error`
  carries that code.

One composition per assignment, not one per attempt: a brief that already pins a
digest is reused, so a re-run of a held post keeps the evidence it was
commissioned with and its idempotency key does not conflict with itself.
`--recompose` asks for a new composition and is what a fresh week does.

## Cutting over

The cron entry stays as it is. The lane switches from `--legacy-cli` to the new
caller **after one successful disposable run**, in this order:

1. **Compose only** (proved 2026-12-09, see below):
   `run_editorial_weekly.sh --preflight --tenant cust_disposable_intake
   --project cmxfcvujg000moyz1sajxfhlx`. Read the digest, the pins and the gaps;
   confirm the brief on disk pins that digest and names no URLs.
2. **One disposable generation**, still not a customer: the same two flags plus
   `--destination-adapter filesystem`, with `EDITORIAL_TOKEN` set to a token the
   service issues for that tenant. Confirm the envelope's `state`, its
   `evidenceSource.hash` (the same digest), and `delivery.state`.
3. **The real week**: the plain command, no flags. The report must read
   `completion_status: "success"`, and its `manifest_hash` must match the digest
   the preflight printed for that composition.

Rollback is `--legacy-cli`, pinned to the release that ran before the cutover:
it invokes `${EDITORIAL_ROOT}/.venv/bin/editorial run` exactly as before, with
`EDITORIAL_ROOT` defaulting to `/home/admin/editorial`. Do not run both in the
same week — one active author per lane, and the same idempotency key in two
systems is two articles.

## What the host must provide

None of this is per tenant except the project mapping:

| Name | Where | Why |
|---|---|---|
| `EVIDENCE_PROVIDER_URL` | `bin/run_editorial_weekly.sh` default: `https://evidence.weareheadless.com` | the manifest's origin |
| `EVIDENCE_PROVIDER_TOKEN` | `/SOCIAL/configs/evidence.env` (as `PROVIDER_TOKEN`) | one app-to-app credential for every tenant; the tenant travels in the body |
| `CRAWLSEO_PROJECT_ID` | the lane's `.env`, or `--project` | the tenant's CrawlSEO project, which is an externally issued mapping |
| `EDITORIAL_URL` | default `http://127.0.0.1:8790` | the service |
| `EDITORIAL_TOKEN` | the lane's `.env` | the service's bearer for this lane; needs `write` and `publish` |
| the service's own `WIX_API_KEY`, `WIX_CMS_SITE_ID`, `EDITORIAL_ADAPTERS=filesystem,wix_blog` | the service's environment | the adapter publishes and reads back; the lane does not |

A tenant is never given a provider token, and there is no enable flag: the
manifest route reads the tenant from the request and the service refuses a
bearer that may not name it.

## The report the monitor reads

`data/weekly_market_article_report.json` keeps the keys it always had —
`completed_at`, `completion_status`, `mode`, `post_id`, `state`,
`editorial_outcome`, `receipts`, `error` — and adds the ones that make a
publication re-checkable: `manifest_hash`, `manifest_id`, `manifest_pins`,
`manifest_gaps`, `outcome`, `evidence`, `delivery`. Both callers map it through
`scripts/weekly_article_report.py`, so the legacy and the new path cannot drift.

`completion_status: "success"` means the post reached `published` **and** a
locale carries a verified receipt. A state without a receipt is a failure.

## Recorded: the first live preflight (2026-12-09)

`run_editorial_weekly.sh --preflight --tenant cust_disposable_intake --project
cmxfcvujg000moyz1sajxfhlx`, against the deployed provider:

| | |
|---|---|
| manifest | `m_83fe802196d43fc1757a8431`, `sha256:6e2622a49d1ff3ea20bfffc28e78294825c9cc2f9497f99acf6f9f80c9c1a8c0` |
| pins | context `profileRevision: 3`, knowledge revision `3` (`working`), no crawl, no research |
| gaps | `crawl_unavailable`, `research_unavailable` |
| passages | 0 — the disposable tenant has no crawl and no finished run, so a generation would hold `needs_input` |
| brief | `data/editorial/weekly_brief.json`, 12 URLs dropped, `min_sources: 3`, research context kept |
| stopped | before `POST /v1/generations`; no envelope, no report, nothing published |

A second preflight of the same pinned brief answered the same digest with
`reused: true` and made no compose call.

Two things the first live attempt found, worth not rediscovering:

- **urllib is refused by this host's edge.** `POST /v1/manifests` through
  `urllib.request` answers `403` with Cloudflare's `Error 1010` ("blocked access
  based on your browser's signature") — the same request through `httpx` or
  `curl` answers normally. The caller uses `httpx`; a 403 that reads like a bad
  token was a TLS fingerprint.
- **`createdAt` is the provider's clock.** `manifest_request` has no field for
  the assignment instant, so the week travels as `scope.window` and the digest
  is what pins the composition.

## What this lane does not do yet

- The service running on this host answers a manifest brief but is configured
  with `EDITORIAL_ADAPTERS=filesystem` and no `susimacdonald` token; the cutover
  needs that host configuration and a restart, which is a deploy, not a code
  change.
- Nothing checks a manifest's `expiresAt` as a refusal. It is recorded
  (`evidenceSource.expired`) so a stale composition is visible; a policy for it
  belongs with the caller, not with the verifier.
