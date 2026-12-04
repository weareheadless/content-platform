# Status — listing pipeline, 2026-12-03

Pinned context for the next session. Everything below was measured or changed in
this conversation; nothing is aspirational unless it says so.

## The mission this serves

`docs/listing-content-architecture.md` is authoritative. The goal is one clean,
reproducible pipeline from BrokerCenter (the Drive source) through extraction and
the catalogue, out to two consumers — Wix Headless (susimacdonald) and Casamigo —
in both languages, with exhaustive listings rather than thin ones. Then collectors
per developer/city, then removal of legacy `reaiupdate`, then the Casamigo and Wix
listing page rebuilds.

**Not this session's job:** translations of legacy content (a separate
conversation). This session is the wiring for *new* items.

## The discovery chain, as it actually works

```
BrokerCenter (shared Drive, public, no per-folder credentials)
   ↓  cron, Mondays 06:00  →  /REAIupdate/bin/launch_basetotal_sync.sh
      → sync_basetotal.py → data/basetotal_snapshot.json (633 developments, 615 with a folder link)
   ↓  PM2 `mcp_scanner`, hourly  → scans each development's stored folder id
   ↓  catalogue → wix_service / payload_listing
```

**There is no crawl of the BrokerCenter root.** Discovery is a weekly snapshot
scrape; the scanner only asks "is folder `<id>` still there?". A folder that is
renamed, moved or unshared under a new id is therefore indistinguishable from a
deleted one. This is the single most important structural fact in this document.

The PM2 apps and what they really do:

| PM2 app | Reality |
| --- | --- |
| `mcp_scanner` | hourly per-development scan; healthy, currently mid-cycle |
| `mcp_admin` | **a web UI**, plus a button that queues a scan. It does not crawl. |
| `mcp_jobs` | catalog job runner |
| `mcp_server`, `mcp_landing` | API / landing |

`sync_basetotal.py` prints `Removed (not on basetotal): 421` and **writes
nothing** — it is a counter increment, not a state change. That is why removals
were invisible.

## What was built and verified this session

All pushed to `docs/listing-content-architecture` on `content-platform`.

| Commit | What it does |
| --- | --- |
| `33eae37` … `a288be3` | Wix Headless port, isolation, write-once pins, sale class |
| `61cfb3f` | Casamigo upload fails loudly instead of publishing a gallery-less draft |
| `6c0098a` | Brochure is a lead magnet: expiring signed URL, brochures only |
| `5598f3c` | Product carries the geocoded address and a real Lexical `body` |
| `626c651` | Developer entity derived from documents |
| `31f6b3a` | Reputation contract: findings carry a URL and a date, never a judgement |
| `09649f9` / `6e5dc8d` | CV reader; fixed the provider chain |
| `db412ab` | Fixed the token budget (reasoning counts) and an unsafe merge rule |
| `4562b6d` | A deleted Drive folder no longer reads as an empty one |
| `8de0b7a` | Freshness gate: evidence age, not cause |
| `22c0848` | A development that leaves the source stays listed, marked stale |

**Casamigo media is fixed and live.** `media.owner_note` was missing from its D1,
so every upload failed since 2026-11-22. Release
`rel-20261203194500-casamigo-media-owner-note` applied it; uploads return 201 and
`akua` published with 8 images (product 469, receipt 1149). Filed as
`weareheadless/site-agent#644`, which also carries the remaining fleet scope.

**Wix Spanish is blocked on one credential.** The code is fixed (schema creation,
page-2 lookup, `SCHEMA_ENTITY_TYPE` now follows the collection). Creating the
schema returns **403**: the key in `/REAIupdate/.env` needs
`SCOPE.DC-MULTILINGUAL.WRITE_TRANSLATION_SCHEMA` and
`SCOPE.DC-MULTILINGUAL.WRITE_TRANSLATION_CONTENT`. Content *read* already works.

## The numbers that define the problem

Measured, not estimated.

| Measure | Value |
| --- | --- |
| Developments | 775 (730 active) |
| Drive-mapped | 669, of which 195 folders return **404** |
| Developments with documents | 515 |
| Documents | 15,811 — 3,648 PDFs, 11,971 images |
| Documents with extracted text | 3,512 |
| Classed `other` | 11,485 |
| Developers | 158 (99 with a CV behind them, 63 with a project history) |
| Named by a document | 75 developments |
| Freshness | **123 fresh, 187 stale, 465 expired** |

**Only 123 of 775 developments have evidence under 90 days.** 465 cannot support a
present-tense claim. The gate now withholds their price and shows a notice rather
than asserting a stale figure.

## Decisions already made (do not relitigate)

- Sale class is **read from documents** by an LLM with a verified quote; rules are
  only a fallback.
- A **brochure** is the only public document. Price lists and CVs are evidence and
  are never linked: NAMAS Tulum's price list literally says "confidential,
  distribution prohibited".
- **A marketer is not a developer.** `marketer` is who sells units. Developer
  names come from documents only.
- Developer research is justified by **consistency**, not cost.
- Reputation is **sourced findings, never judgements**. No adjectives. Right of
  reply before any adverse finding is shown.
- A source that stops answering is marked **stale, never removed**. The listing
  stays with a notice that current information is not being shared.
- We never claim **delivered on time** — only 296 of 775 have a planned date and
  there is no actual-completion field.
- Casamigo product schema gaps identified: brochure relation (real), `priceMaxMinor`
  is a *category* field, not a product one. Developer entity lives in the
  catalogue, **not** the shared Payload schema.

## Open, in the order they block things

1. **BrokerCenter root crawl — the missing piece.** Nothing enumerates the root,
   so `refresh_from_root()` has no caller. Needs the root folder id (or discover
   by name), and a name-matching rule so a rename reads as a move not an absence.
   Also: is every development a direct child, or are there year/city/broker
   levels? The repo's cache shows 15 roots were walked once — likely the old shape.
2. **The 421 `Removed (not on basetotal)`** need reconciling against the 633 the
   snapshot holds before anything is marked stale at scale. Wire the sync so
   absence becomes `source_presence.mark_stale`, not a counter.
3. **Full CV pass** stopped at 170 of 218 reads (96 developers). The remaining
   CVs need a re-run now the token budget is fixed.
4. **Research pass** for developers with no history and developments whose
   leaflets never name a builder (~340).
5. **Wix Spanish** — one credential away.
6. **The other 4 tenants** missing `media.owner_note` (site-agent#644).

## Traps that cost time — read before touching these areas

- **`max_tokens` covers reasoning, not just the answer.** One CV spent ~7.7 KB
  reasoning before emitting a brace. Short budgets truncate JSON and read as
  "not a valid CV". 32,000 is the working ceiling.
- **CommandCode returns the answer in `reasoning_content`** with `content` empty.
  Reading only `content` silently discards a correct answer.
- **`llm.env` is the standard** (opencode / commandcode / openrouter). Entrim is
  retired and is now out of both chains. `commandcode` was silently dropped
  because its base URL had no default.
- **A Drive 404 must not be read as "empty".** `'<id>' in parents` returns zero
  rows and no error for a missing folder. `_error_code` also read `e.resp.status`
  as an attribute when it is a dict key, degrading every 404 to `failed`.
- **Developer name merging is dangerous.** `Inversiones Capital` reduces to
  `capital` and absorbed four unrelated companies before the rule was tightened.
  A name made only of business words is not an entity; a single word is too weak
  to merge on when it is a place or a kind of business.
- **Filing documents are not CVs.** A SAT constancia or CSF carries a tax ID. The
  detector only refuses a document that *opens* with a fiscal heading; failing
  open is correct (a wasted call vs a lost developer).
- **`/REAIupdate` data is live input.** `basetotal_snapshot.json` and `dev_data/`
  are there, not under `/srv/content-platform`.

## Test and environment notes

```bash
# from /srv/content-platform/mcp
TMPDIR=/dev/shm PYTHONPATH="/srv/content-platform/mcp:/REAIupdate/reai-venv/lib/python3.10/site-packages" \
  /SOCIAL/site-agent/.venv/bin/python -m pytest tests/ -q
```

1,045 tests pass. `TMPDIR=/dev/shm` is required — the root filesystem is ~90% full
and a suite without it takes hours.

GitHub access uses `GITHUB_PROJECTS_TOKEN` from `/SOCIAL/configs/github.env` as
`GH_TOKEN`; the `github_*` MCP tools 404 on these repositories, so use `curl`.
