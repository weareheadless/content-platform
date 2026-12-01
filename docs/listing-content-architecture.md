# Casamigo content and site architecture

Status: **measured 2026-12-01 — plan revised against what is actually live.**
The project is frozen because every change is expensive, not because anything is
broken: the scanner, extraction and unit-type pricing all run. §5 records the
measured state and §1.3 records the corrections. Nothing here has been migrated.
Written: 2026-12-01. Revised same day after mapping every repository involved.
Scope: how content is produced, stored and rendered for Casamigo listing pages,
and where each part of that lives across the repositories on this host.

This document is both the plan and the map.

**If you are picking this up cold, read in this order:**

1. **§5** — what is actually live. The public listing pages are 361 Webflow
   snapshots; the redesign only reaches `/preview`, which is `noindex`. If you
   read one section, read this one.
2. **§1** — the cycle measurement, and the assumption it overturns.
3. **§6.5** — the store. A central store as the record, each tenant's D1 as a
   published copy. A website cannot read a central database at render.
4. **§11** — the order of work, **§12** the tickets, and **§15** for effort
   and rollback.

The document exists in this shape because the pieces were spread across five
repositories, two of which nobody had named, and that confusion is itself a cause
of the unmaintainability it describes.

---

## 1. The `reaiupdate` / `mcp` cycle, measured

**Done, 2026-12-01. The answer changed the plan.** It was assumed to be an import
cycle requiring a rebuild. It is not: there is one real import, and `mcp/` already
stands alone (§1.3). Read this before §5, because the assumption it overturns is
the reason two previous rebuilds were abandoned.

### 1.1 The situation, measured 2026-12-01

`/srv/content-platform` holds two Python trees that *appear* to be mutually
dependent. They are not — the classification in §1.3 shows one real import. The
table below is what was measured before classification, and is kept as the
starting observation:

| | `reaiupdate/` | `mcp/` |
| --- | --- | --- |
| Python files | 149 | 155 |
| Stated role | the older research/editorial pipeline | the MCP server |
| Actual role | research, editorial, Wix publishing, listing import | MCP server, scanner, extraction, jobs |
| Imports the other | 11 references | 34 references |

`mcp/` genuinely speaks MCP (`mcp.server.mcpserver`, stdio and streamable HTTP on
:8765), so its name is accurate. It was believed it **could not run without the
legacy tree**. That belief was the whole problem, and it is false: `mcp_server`
imports cleanly with no `reaiupdate` module loaded (§1.3).

Both sides also own overlapping work — price scanning, extraction and
classification exist in both (`mcp/mcp_server/scan_service.py`,
`price_sqm.py`, `extractor.py`, `classifier.py` versus
`reaiupdate/intelligence/`).

**This was initially recorded as a cycle.** It is not — see §1.3, which
classifies all 45 references and finds one real import. The paragraph above is
kept because the *appearance* of a cycle is what stopped two previous attempts,
and that is worth being able to recognise again.

### 1.2 The measurement method (performed, see 1.3)

The 45 cross-references were classified into three buckets. The result is §1.3;
this subsection records the categories so the classification can be challenged.

1. **Shared utility** — config, db, llm chain, job service, logging. These are not
   business logic and can move into one shared package both sides import. Expected
   to be the majority.
2. **Duplicated logic** — the same job implemented on both sides (price scanning,
   extraction, classification). This is the real overlap and must be resolved to
   one owner.
3. **Accidental** — a single script reaching across for a helper it should own, or
   a leftover import after a function moved.

### 1.3 The measurement, performed (2026-12-01)

All 45 cross-references classified. **This section is the answer, not the plan
for the answer.**

#### `reaiupdate` → `mcp`: 12 matches, 11 real (one is `reaiupdate`'s own file)

| Reference | Bucket | Verdict |
| --- | --- | --- |
| `orchestrators/app.py:56-57` — `pulse`, `wire` | shared utility | top-level import; the only two that make the seam hard |
| `generate_investment_brief.py` × 4 — `config`, `extractor`, `extract_info` | shared utility | all lazily imported inside functions |
| `wix_city_guides.py` — `llm_chain` | shared utility | lazy |
| `refresh_city_brochure.py` — `job_service` | shared utility | lazy |
| `build_pulse_dashboard.py` — `pulse` | shared utility | lazy, path-inserted |
| `process_market_data.py` — `mcp_city_source` | **this is `reaiupdate`'s own file**, not `mcp/` | misclassified by name |

#### `mcp` → `reaiupdate`: 34 references

| Bucket | Count | What it is |
| --- | --- | --- |
| `load_dotenv("/REAIupdate/.env")` | 17 | reading a shared secrets file by path |
| `REAI_ROOT` / `dev_data` / `data` paths | 9 | reading shared data files by path |
| comments and docstrings | 6 | prose references, not imports |
| **actual Python import** | **1** | `hubspot_newsletter/editorial.py` → `build_weekly_evidence` |
| docstring mention | 1 | `hubspot_newsletter/select.py` |

#### The verdict

> **There is no import cycle.** There is **one** real import from `mcp` into
> `reaiupdate` (a HubSpot newsletter helper), and **ten** from `reaiupdate` into
> `mcp/` (the twelfth match is `mcp_city_source`, which is `reaiupdate`'s own
> file). Of those ten, only two (`pulse`, `wire` in `app.py`) are top-level.

Verified: `mcp_server.config`, `.extractor`, `.pulse`, `.job_service` **import
successfully with no `reaiupdate` module loaded at all**. `mcp/` is already
capable of standing alone. The 34 "references" are overwhelmingly a shared
`.env` file and shared data paths — configuration, not coupling.

#### What the cycle classification means

The original diagnosis was **wrong**, and it was wrong in a way worth recording
because it drove two abandoned rebuilds. The tangle is not 45 references between
two 150-file trees. It is:

- **2 top-level imports** that must move to a shared package (`pulse`, `wire`),
- **1 real import** from `mcp` to `reaiupdate` that must be relocated
  (`build_weekly_evidence` in the HubSpot newsletter),
- **26 path references** to a `.env` and two data directories (`REAI_ROOT`,
  `dev_data`, `.env`) that must become configuration.

That is a few days of mechanical work, not a rebuild driver. **The import graph
is not the reason the system is unmaintainable.** The reason is in the next
subsection, and it took a user telling me what it actually feels like to see it.

#### `price_updater` is dead, and its death is the real story

It is not "unscheduled". It is 3,695 lines that nothing invokes: not cron, not PM2, not any
script. Its only references are a comment in `orchestrator.py`'s script list, a
test file, and a docstring elsewhere saying not to re-engineer it. It writes to
Qdrant, which is not running. It is slow, expensive and unreliable, and it was
replaced. **Nothing in the plan below should try to revive it.**

**It was replaced by two simpler things, which are live:**

| Replacement | Where | Evidence |
| --- | --- | --- |
| price per m² **by unit type** | `mcp_catalog.db` → `price_sqm` + `price_sqm_history` | 1,108 rows, 412 developments, 752 under 90 days, written by the scanner through `sync.py` |
| the **developer's own price sheet**, shared rather than redrawn | `price-list-url` → the sheet panel in `ListingSpread` | the page already renders "The current price list / Open the price list" |

`price_observations` (2,476 rows, last written 2026-10-06) is a **legacy table
from `price_updater`'s shape**, backfilled out of the wide `price_sqm` rows by a
manual script. It is not the live price path and treating its age as a symptom
was wrong. Per-listing price tables are gone by design: a price table per listing
was the thing being replaced.

#### Why the system feels frozen — the correct diagnosis

> Any update is too complicated, so it became hard to move on with the website.

That is not a scheduling problem and it is not an import-cycle problem. It is a
**cost-of-change** problem, and the measurement shows exactly where the cost is:

| What a change touches | Cost | Why |
| --- | --- | --- |
| The public listing page | **cannot ship** | 361 snapshots shadow the route (§5.2) |
| Anything about pricing | high | 3 incompatible URL forms, expired signatures, and a dead 3,695-line engine still in the tree |
| The memo's wording or layout | high | generated HTML, then ~505 lines of frontend repair (§3) |
| The catalogue's facts | high | 1,148 HTML values, 5 attributes carrying presentation |
| Where a listing comes from | high | the importer reads a frozen Webflow export, not the store |

**Every one of those is a place where a small change requires a large,
cross-repository, unverifiable edit.** So nothing gets changed, and the website
stands still even though the parts underneath keep running.

The fix is not a rebuild. It is to **delete the things that make each change
expensive**, in order of how much they block:

1. The snapshots — they make shipping *impossible*, not merely hard (§5.2).
2. The dead `price_updater` and its tables — they make pricing look hard when the
   live path is one column of `price_sqm`.
3. The generated HTML and its repair layer — they make every copy change two
   changes (§8).

### 1.4 The position this measurement actually supports

**Repair the graph, rebuild the path.** Those are different jobs and the earlier
draft of this document merged them.

- **Repair** — the import graph. A shared package for `config`/`llm_chain`/
  `pulse`/`wire`/`job_service`, one real import moved, and the `.env` and data
  paths turned into configuration. Days, not weeks. This is what makes `mcp/`
  genuinely standalone and lets the rename happen.
- **Rebuild** — the path from source documents to published listings. It is
  broken not because of spaghetti but because **the last mile is a human**. The
  scanner runs, extraction runs, `price_sqm` is current; the import into Payload
  and the push to the site are hand-run scripts.

The rebuild is therefore *smaller* than this document first claimed: it is a
publisher, not a pipeline. And the freeze is not even that — it is the **cost of
change**, which is why §5.2 (the snapshots) and §14.2 F (deleting the dead price
engine) come before any new code.

### 1.5 The target shape (unchanged, and now the only part that was right)

The store-first shape below survives the measurement intact, because the problem
it solves was never the import cycle — it was that facts live in three places
(MySQL-era exports, the MCP SQLite catalogue, and the tenant's Payload D1) with
no single record and no scheduled path between them.

### 1.6 The properties the target must hold

The target shape, now valid because it no longer rests on the wrong diagnosis:

```
   SOURCES            PIPELINE              STORE           SYNC         SERVED
 ┌────────────┐   ┌───────────────┐   ┌────────────┐   ┌─────────┐  ┌────────────┐
 │price sheets│   │ extract       │   │            │   │ publish │  │ tenant D1  │
 │brochures   │──►│ classify      │──►│  store     │──►│ to each │─►│  └►Payload │
 │web research│   │ normalise     │   │ (record)   │   │ tenant  │  │  └►page    │
 │developer   │   │ (no prose)    │   │            │   └─────────┘  └────────────┘
 └────────────┘   └───────────────┘   └────────────┘
                                            │
                                            └──► MCP reads the store directly
```

A website cannot read the store at render: every tenant runs its own Worker and D1,
and that isolation is deliberate. The store is the record; each tenant's D1 is a
published copy. See §6.5 for the full contract.

Properties this must hold:

- **One store, one copy per consumer that needs one.** Casamigo and future sites
  read a published copy in their own D1 (§6.5); MCP reads the store directly; Wix
  is written to by an adapter. No consumer owns the *pipeline*, and no website
  queries the store at render.
- **Extraction produces data, never prose** (§8.2). Prose is a separate step with
  its own inputs and its own gate.
- **No import cycle** — already true of `mcp/` (§1.3); keep it that way as the
  publisher is added. The pipeline is a library with no dependency on any
  consumer, and consumers depend on the store, not on each other.
- **Re-runnable.** Running extraction twice on the same source is idempotent.
- **The old trees are reference, not foundation.** During construction they keep
  serving; they are not extended.

---

---

## 2. The repositories, and what each really is

Five repositories matter. Only three are named in a way that describes them.

| Repository | Path | Actually is | Serves |
| --- | --- | --- | --- |
| `weareheadless/site-agent` | `/SOCIAL/site-agent` | The platform: tenant registry, release queue, provisioning, Ada | every tenant |
| `weareheadless/editorial` | `/home/admin/editorial` | The shared article writer, with an adapter registry | any site, by adapter |
| `weareheadless/content-platform` | `/srv/content-platform` | Research, editorial briefs, and Casamigo import scripts | Wix today; Casamigo imports |
| `weareheadless/casamigo-web` | cloned at `site-agent-api/websites/casamigo/site` | One tenant's site: design, content, route config | casamigo.net |
| — none — | `/SOCIAL/site-agent-api` | **Runtime state, not code.** Not a git repository | hosts everything |

`/SOCIAL/site-agent-api` holds `tenants.json`, each tenant's protected
`tenant.env`, and per-tenant checkouts including the `casamigo-web` clone. It
determines what every tenant serves and is under no version control at all. It
should be treated and named as state, never as a codebase.

### 2.1 What was actually found (2026-12-01)

Four findings that change the plan:

1. **`content-platform` is not Casamigo's pipeline.** It publishes to
   susimacdonald's Wix blog (site `56c47f5c-d185-462a-9587-bccb201763a9`) —
   the editorial brief, the city guides, the weekly article. Casamigo appears 96
   times, but as an *import target*: `import_listing_facts.py`,
   `import_casamigo_articles.py`, `import_webflow_cms_to_payload.py`.

2. **A shared editorial system already exists.** `weareheadless/editorial` takes a
   brief (topic, evidence, voice, policy, locales), writes an article, and
   dispatches to an adapter. Implemented adapters: `filesystem`, `wix_blog`,
   `webhook`. Documented but **not implemented**: `payload`, `worker_d1`, `lemmy`.
   Adding a destination means writing an adapter, not a second editorial system.

3. **The dispatch seam is half-built.** The brief builder writes
   `"tenant": "susimacdonald"` and `"adapter": "wix_blog"` as literals
   (`build_editorial_brief.py`, ~line 339), while the launcher exports
   `EDITORIAL_ADAPTERS="filesystem,wix_blog"` which **nothing reads**. The design
   intended a registry dispatch and it was never wired.

4. **`payload` is the missing adapter** for "any site can use it". The registry
   already documents it; the class does not exist. Casamigo's Worker exposes a
   `/api/helloada/*` bridge with POST and PUT, which is the surface it would use.

### 2.2 The role each repository should have

Stated as a rule, because the current confusion is a naming problem more than a
technical one:

- **The platform owns how content becomes a site.** `site-agent`: registry,
  release queue, provisioning, the runtime that serves a tenant.
- **A writer owns how prose is produced from evidence.** `editorial`: brief in,
  article out, adapter to a destination. It knows nothing about any one site.
- **A research repository owns where evidence comes from.** Today
  `content-platform` does this for both Wix and Casamigo, under a name that
  describes neither.
- **A tenant repository owns what one site is.** `casamigo-web`: its design,
  composition, content and routes. It does not own a content pipeline.
- **State is state.** `site-agent-api` is runtime data with a backup policy, not a
  codebase with a release.

### 2.3 Decision: listings are not articles

Editorial writes **blog articles for Wix, and will later write for more sites.**
Listings stay separate, deliberately, and this is the most important boundary in
this document.

They are different problems and should not share a writer:

| | Article | Listing |
| --- | --- | --- |
| Input | research packet, a question | extracted facts + city brief + developer profile |
| Shape | prose, one voice, 700–1600 words | fixed chapters, keyed sections |
| Judgement | editorial angle | a verdict computed against a cohort |
| Currency | an article is about a week | a listing asserts a position now |
| Failure | it reads badly | it asserts something untrue |

An article may be a little stale and still be a good article. A listing with a
two-year-old price is not stale prose, it is a false claim (§9). That asymmetry is
why listings need their own pipeline, their own gate, and their own contract.

**Editorial may absorb listing synthesis later** once its adapter registry and
evidence contract are proven. Until then, do not merge them. When they do merge,
the listing pipeline should arrive as a *brief shape plus a payload adapter*, not
as a parallel system.

---

---

## 3. The problem this replaces

The listing page is being remade because the previous attempt became
unmaintainable. The diagnosis matters, because the fix has to address it rather
than reproduce it in a different repo.

Three things made it unmanageable:

1. **The generator produces a whole document per listing.** One monolithic call
   writes a 500–900 word memo, with its own HTML, inline CSS, emoji headings and
   layout. Every listing therefore costs two model calls (a Gemini search and a
   DeepSeek write), and every downstream consumer must parse that document to
   recover structure the generator already had.

2. **The website repairs what the pipeline emits.** At the time of writing the
   frontend contained ~505 lines whose only purpose is to undo generator output:
   a heading/emoji rewriter (`memo-voice.ts`), a document splitter
   (`memo-sections.ts`), and an image classifier (`image-kind.ts`). Each is a rule
   that belongs where the data is created, living where the data is displayed. The
   consequence is that any upstream change must be made twice, in two codebases.

3. **Everything runs on a timer.** 38 cron entries, ~149 Python files across the
   content pipeline. Scheduled runs are decoupled from whether anything actually
   changed, so prose drifts while its evidence stands still, and stale listings are
   refreshed with new words over old numbers.

4. **Every change costs a tour of the system.** This is the one that actually
   froze the project, and it is a consequence of 1–3 rather than a fourth cause.
   Changing a price panel meant touching a dead 3,695-line engine, a 332-copy
   embedded calculator and a frozen export; changing the page meant rebuilding
   snapshots; changing the copy meant rewriting generated HTML in two places.
   **None of those changes is large. Each one is large enough, often enough, that
   nothing gets changed.** The measurement in §5 shows where the cost sits.

**The test this design must pass:**

> If a component can be deleted by fixing something upstream, it is debt, not
> architecture.

**A correction, after measuring (§5).** All four are real, and none of them is
"the pipeline is broken". The scanner runs, extraction runs, unit-type pricing
runs. The problem is the **cost of the next change**, and the largest single
contributor is not in this list: 361 committed Webflow snapshots make shipping the
new page impossible, so none of the other fixes can reach a reader either.

The layers above fail that test. The design below is built so that most of the
work disappears rather than moving.

---

---

## 4. Current state (measured, 2026-12-01)

Catalogue: **365 published listings**, 468 total `products` rows, 13 cities.

### Freshness of evidence

`price-list-updated`, the only per-listing evidence date:

| Evidence | Listings | Carries an analyst rating |
| --- | --- | --- |
| Under 90 days | 96 | yes |
| 3–12 months | 98 | yes |
| Over a year | 74 | yes |
| No dated sheet at all | 97 | 84 of them |

Median age of a price list: **118 days**. Oldest: **1,624 days (4.4 years)**.

### Sharing that already exists

| Thing | Count | Note |
| --- | --- | --- |
| Listings per city | Tulum 192, Playa del Carmen 116, Cancún 12, Puerto Morelos 11, Cozumel 9, Bacalar 8 | 6 cities cover 348 of 365 |
| Developers | 219 | 195 have exactly one listing; the largest has 8 |
| Analyst ratings | 257 | across 219 developers |
| Unit-type cohorts | per city, per unit type in `pulse_metrics` | already stored with median, p25, p75 |

### What already works the way this design wants

- **`cityBrief()`** (`src/lib/city-brief.ts`) fetches a shared market desk at
  render time and every listing in that city reads the same object. The city
  module is conceptually already built. Current `as_of`: 2026-11-30.
- **`marketVerdict()`** (`src/lib/market-position.ts`) computes a listing's
  position against the city cohort at render. No model call, no stored prose,
  always consistent with the numbers it reads.
- **`pulse_metrics`** in the brief already carries per-unit-type `median_price_sqm`,
  `p25_price_sqm`, `p75_price_sqm` and `development_count`. The cohort data this
  design relies on exists.

### Known defects that motivate the split

- The memo generator emits a fixed four-section template with emoji headings and
  inline styling. 357 of 360 memos carry the same headings verbatim; 1,180 of
  1,502 headings contain emoji.
- `media.sourceKind` is empty on all 3,223 records, so nothing downstream knows
  whether an image is a photograph, a render, or a construction photo.
- 661 media records have never been analysed.

---

## 5. What is actually live (measured 2026-12-01)

This was missing from every previous version of this document, and it changes
what "rebuild" means. The pipeline is not merely untidy: **most of it does not
run, and the part that publishes to the site is a human.**

### 5.1 What runs, and what is dead

Two different things are wrong, and conflating them has caused most of the
confusion in this document.

| Step | State | Evidence |
| --- | --- | --- |
| Scan developer Drive folders | **live** — 626 roots, 633 developments | `scanner_runs` id 414 running; 287,307 `drive_scan_attempts`, latest 2026-12-01T23:00 |
| Extract documents | **live** — 61 extracted today | `documents` / `extracted`, 2,576 rows |
| Price per m² by unit type | **live** — written by the scanner via `sync.py` | `price_sqm` 1,108 rows, 412 developments, 752 under 90 days |
| Price per listing (`price_updater`) | **dead and replaced** | no cron, no PM2, no caller; requires Qdrant, which is not running |
| `price_observations` | **dead** — last row 2026-10-06 | a `price_updater`-era table, manually backfilled from `price_sqm` |
| Import facts into Payload | **manual** — 0 cron entries for `ops/` | every importer is a hand-run script |
| Push brochure/memo to the site | **manual** | `push_listing_preview.py`, run by hand |

**The distinction that matters:** the scanner works, the unit-type pricing works,
and the extraction works. What is dead is the per-listing price engine, which was
deliberately abandoned because it was slow, expensive and unreliable. What is
manual is the *last mile* from store to site.

So this is not a broken pipeline. It is **a working back half with a dead branch
still in the tree, and a manual front door.**

### 5.2 The route: why the redesign is not live, and how it ships

**The finding.** `public/property/` holds 361 committed Webflow HTML snapshots
(plus 284 Spanish). Next.js resolves static files in `public/` **before** dynamic
routes, so `/property/<slug>/` never reaches the React page. It serves a 2
November export.

The React page is real and works — `/preview/listing/<slug>/` renders 13 chapter
sections. That route is `robots: noindex, nofollow`. So the redesign is
demonstrable and not shipped, and every release receipt saying `verified` is
correct about the surface it was told to check.

**Why it happened, without blaming anyone.** The preview route was the right
first move: it let the redesign be reviewed against the old page without risking
a listing. The mistake was sequencing — the cutover was treated as a later step
and the later step never came. 361 snapshots then accumulated as the de facto
public site.

**What shipping requires:**

1. Delete `public/property/` and `public/es/property/` (200 MB of repo, 645
   files). This alone removes the shadow.
2. Confirm `/property/<slug>/` resolves to the React page, reads Payload, and
   renders the same chapters the preview does.
3. Verify **on the public URL**, not the preview, at 1440 and 390, in both
   locales, for a listing with full facts and a listing with none.
4. Keep `/preview/listing/<slug>/` as the review surface, or delete it; either
   way it stops being the only place the design exists.

**Acceptance:** `curl https://www.casamigo.net/property/<slug>/` returns
`lu-chapter` markup, and no `public/property/` directory exists in the repo.

**The risk, stated plainly:** 361 pages currently in Google's index change their
markup and their URL stays the same. That is the normal risk of any redesign and
it is smaller than it looks here, because the snapshots are already stale
(2 November) and their price links are dead (§5.3). What must not happen is
deleting the snapshots before the React route is verified on the public origin
behind a flag or a single listing.

**Order within this section:** verify the React page on one public URL first
(rewrite or a temporary route), then delete the snapshots, then verify all
locales. Do not delete first.

### 5.3 Price lists: the sheet is shared, and that decision is right

**The design decision is correct and should be kept.** A listing does not draw its
own price table. It shows the developer's own sheet, labelled as the developer's
sheet and dated. That is honest (the developer is the authority), it is cheap (no
per-listing price parsing at render), and it removes the thing `price_updater` was
for.

Two channels carry price today, and they are not the same thing:

| Channel | Where | Live? |
| --- | --- | --- |
| **The sheet** — the developer's own document | `price-list-url` → the "current price list" panel | **broken: 403/404** |
| **Price per m² by unit type** | `price_sqm` + `price_sqm_history` | **live** — 1,108 rows, 412 developments, 752 under 90 days |

So pricing is not a pipeline to rebuild. It is one broken link form and one
working table.

**Why the links are broken.** `price-list-url` stores a **signed, expiring** nginx
URL (`mcp_server/links.py`, `exp` + `md5`). A credential was written into a content
field, and it expired. Sampled, every form fails:

| Form | Listings | State |
| --- | --- | --- |
| `…/price_list/<id>.pdf?md5=…` | 217 | 403 |
| `…/doc/price-list` (stable route) | 51 | 302 → signed file → 403 |
| `…/images/price_list/<id>` | 16 | 404 |
| Google Drive links | 45 | unverified |

**The fix is the stable route, and it already exists.** `/doc/price-list` is the
right shape: the stored value names a development, and the server signs at request
time. Two changes make 329 listings work again:

1. Store `/doc/price-list` for every listing; never store `exp=` or `md5=`.
2. Make that route sign and redirect on request, so it cannot expire.

**The page must not silently say "no pricing" when the sheet lapses.** The panel
should distinguish three states: sheet available (open it), sheet unavailable
(say so, with the date of the last sheet we saw), and never had one. The current
behaviour collapses all three into one sentence, which is the same honesty defect
as the freshness gate (§9).

**Acceptance:** every published listing's `price-list-url` returns a non-4xx from
the public origin; no stored attribute contains `exp=` or `md5=`; and a lapsed
sheet reads as lapsed, with a date, not as absent.

### 5.4 What the human-visible state actually is

| Thing | State |
| --- | --- |
| Public listing pages | Webflow snapshots from 2026-11-02 |
| Redesigned listing page | works, `noindex` preview only |
| The price sheet | 403 — the signed links expired |
| Price per m² by unit type | live — 412 developments, 752 under 90 days |
| Per-listing price tables | retired by design; `price_updater` dead, replaced |
| Memo / analysis | present in D1; the page cannot show the price panel |
| Scanner | running, 61 documents extracted today |
| Store → site | manual |
| Catalogue store | `mcp/data/mcp_catalog.db`, 394 MB, 46 tables, live |

Everything below is how to fix that list. Note what is **not** on it: the pricing
logic, the extraction, the store, the scanner. Those work.

---

---

## 6. The design

Four layers. Only the fourth generates text per listing, and only the first is
scheduled.

```
  ┌─────────────────────────────────────────────────────────────┐
  │ 1. RESEARCH        shared, slow, scheduled                  │
  │    city brief        (weekly  × 6 cities)                   │
  │    developer profile (monthly × 219 developers)             │
  │    → stored as shared documents, read at render             │
  └─────────────────────────────────────────────────────────────┘
                              │
  ┌─────────────────────────────────────────────────────────────┐
  │ 2. COMPUTATION     no model, evaluated at render            │
  │    unit-type positioning (price/m² vs city cohort)          │
  │    the verdict and its wording                              │
  │    → always current, because nothing is stored              │
  └─────────────────────────────────────────────────────────────┘
                              │
  ┌─────────────────────────────────────────────────────────────┐
  │ 3. ASSET FACTS     extracted per listing, deterministic      │
  │    price, unit mix, HOA, delivery, amenities, documents      │
  │    → structured fields, no prose, no model                   │
  └─────────────────────────────────────────────────────────────┘
                              │
  ┌─────────────────────────────────────────────────────────────┐
  │ 4. SYNTHESIS       per listing, generated, on-demand         │
  │    the paragraph about THIS building specifically            │
  │    → the only layer that scales with listing count           │
  └─────────────────────────────────────────────────────────────┘
```

A listing page is an **assembly** of the four, not a document to be parsed.

### 6.1 Research layer (shared, slow)

Two document types, both keyed and shared, both read at render.

**City brief** — key: city slug. Already implemented. Contains market state,
thesis, tailwinds, headwinds, known gaps, pricing coverage, per-unit-type pulse
metrics, neighbourhood observations, listings index. Refresh weekly. Cost: one
run per city, ~6 calls, not 365.

**Developer profile** — key: developer name, normalised. New. Contains years
active, completed projects with delivery dates, track record notes, verified
sources. Refresh monthly.

Developer research saves almost no calls (195 of 219 developers have one listing),
so it is **not** justified by cost. It is justified by **consistency**: a company
described once cannot contradict itself across its buildings, whereas 219 separate
descriptions of the same developer will.

Both documents carry an `as_of`. The page states it. A stale brief is visible as
stale rather than silently assumed current.

### 6.2 Computation layer (no model)

Everything that is arithmetic over data already held. This is where the
"analysis for one-bedrooms in Tulum" lives — **it is not a research module and must
not be an LLM call.**

- `marketVerdict()` positions a listing's price/m² against the city cohort for its
  unit type, using `pulse_metrics`.
- The verdict is presented primarily as a **computed fact**, not as prose: this
  listing's price per m², the cohort median, and the quartile band it falls in.
  Wording is a short framing sentence around those numbers, not the substance.

  **A fixed sentence with only the digits changed is the SEO duplication problem
  returning by another route** — 192 Tulum listings all saying "X% above the
  one-bedroom median" is a template to a reader and to a crawler. The computed
  figures, the band, and the position on the axis carry the meaning; the sentence
  is kept short precisely so there is less of it to be duplicated. If the wording
  ever becomes the main content of the section, the design has drifted.
- Any derived figure (price per m², spread against median, quartile position) is
  computed, never stored and never written by a model.

Rationale: a model asked to restate a median will restate it differently on every
run. That is the drift problem already observed in the memo prose. Arithmetic does
not drift.

**Open question to resolve before migration** (§15): whether `pulse_metrics`
coverage is sufficient for every listing to get a cohort verdict, or whether some
listings fall back to the "no verdict" state.

### 6.3 Asset facts (per listing, deterministic)

Already extracted; already stored as `product_attributes`. Price, unit mix, size
range, HOA, delivery status, amenities, services, financing, closing costs,
documents, developer name.

The work here is not extraction — it is **contract**: these must be typed fields
with known keys and known nullability, not free HTML blobs. Today several of them
(`hoa-estimation-html`, `closing-costs-html`, `financing-plans-html`) arrive as
HTML with inline styles and embedded `<script>` calculators, which is why the
frontend needs `RichBlock` and a cascade of overrides.

**Target:** these become structured values (`hoa_monthly`, `hoa_currency`,
`hoa_source_quote`, `closing_costs: [{label, amount, currency}]`) and the page
renders them. If a calculator is genuinely needed, it is one component in the
website, not a script embedded in a data field.

### 6.4 Synthesis (per listing, generated, rare)

The only text a model writes per listing: the paragraph that is genuinely about
this building rather than its city or its cohort. It receives:

- the asset facts for this listing,
- the city brief (shared),
- the developer profile (shared),
- the computed verdict (already calculated),

and returns **plain prose with no markup, no headings, no styling**.

It is regenerated only when one of its inputs changes: a new price sheet, a new
brief for its city, a new profile for its developer. Not on a timer.

This is the layer that scales with listing count, and it is deliberately the
smallest.

### 6.5 The store: where facts live, and where they are served

This section was missing and it is the one that decides everything else. It is
settled here rather than left open.

#### The constraint that decides it

Every tenant runs its own Worker and its own D1 (`helloada-casamigo`,
`helloada-casamigo-mail`). That isolation is deliberate and is part of the
platform contract: a tenant's runtime cannot reach another tenant's data, and a
Worker serves from its own bindings.

Therefore **a website can never read a central database at render time.** "One DB
that every site reads" is not buildable on this platform, and any plan that says
it is a plan that will be abandoned at the first deployment.

#### The resolution: store upstream, copy downstream

```
  SOURCES           STORE (central)          SYNC            SERVED (per tenant)
  ─────────         ────────────────         ────            ────────────────────
  price sheets  ──► listing facts       ──►  publish    ──►  tenant D1 ──► Payload
  brochures         research docs           (idempotent)      ▲                │
  web research      classification                            │                ▼
  developer         synthesis text                     MCP reads          listing page
                    audit trail                        the store          (render)
```

- **The store is the system of record.** Extraction, research and synthesis write
  here and only here. It is where re-running is idempotent and where the audit
  trail lives.
- **The tenant's D1 is a published copy.** A sync step pushes the facts that tenant
  needs into its own D1, where Payload serves them exactly as it does today. The
  website's render path does **not** change — this is the single most important
  property of this design, because it means the rebuild does not require touching
  every Worker.
- **MCP reads the store directly.** It is a tool server, not a request-serving
  runtime, so central read is correct for it.
- **Wix does not read the store.** The editorial adapter writes outward to Wix, as
  it already does.

#### Why this is the right shape, not a compromise

The existing importers already work this way, mechanically. `import_listing_facts.py`
POSTs facts to `https://www.casamigo.net/api/workspace/content` with the tenant's
bearer token. The push-a-copy model is therefore not new invention.

What is wrong is the *source*: those importers read a frozen Webflow export
(`20261104T013920Z`) rather than the live store. So the copy is scraped from a
month-old snapshot while a current catalogue sits one directory away. The fix is
to point the publisher at the store, not to invent a publisher.

That also means the migration is incremental by construction: each fact can be
moved from "scraped and pushed" to "read from the store and pushed" without any
change to the consuming end, and without a fleet-wide cutover.

#### The store already exists, and that changes this section

An earlier draft of §6.5 designed a store from nothing. It does not have to be
designed. `mcp/data/mcp_catalog.db` is 394 MB, 46 tables, live, and is already
the catalogue of record for most of the business:

| Table | Rows | What it is |
| --- | --- | --- |
| `developments` | 775 | the catalogue: slug, name, location, delivery, lifecycle |
| `documents` | 15,766 | scanned source files, typed and dated |
| `extracted` | 2,576 | what each document said |
| `price_observations` | 2,476 | dated price points per unit type |
| `city_briefs` | 13 | the shared research document |
| `publication_drafts` | 1,289 | per-target drafts, `mcp` and `webflow` |
| `market_snapshots` | 3,431 | cohort data behind the computed verdict |

Identity already works too: **408 of 468 Casamigo listings resolve to a
`developments` row**, and 330 of those only after stripping a city suffix
(`aak-g01-tulum` → `aak-g01`). That mapping is the one real defect in identity,
and it is a lookup, not a redesign.

**So the job is not to build a store.** It is to:

1. **Name it as the record** — it is currently an implementation detail of `mcp/`,
   which is why the doc missed it. It becomes the store, with `as_of` and
   provenance already largely present.
2. **Give it a scheduled path out** — `publication_drafts` has targets `mcp` and
   `webflow`; `payload` is missing, and `payload_listing.py` exists but nothing
   calls it on a schedule.
3. **Stop the second record** — `ops/` reads a frozen Webflow export
   (`/mnt/storage/casamigo-export/20261104T013920Z`, 3 November) and ignores the
   store entirely. Two sources of truth, one of them a month old.

**This is a materially smaller plan than "build a store", and it is the honest
one.** The most valuable code in this repository already works; it is
unscheduled and unread.

#### What the store must hold

Six kinds of record, with different lifetimes. Do not flatten them into one table
— and note that five of the six already exist in `mcp_catalog.db` (§6.5).

| Record | Key | Written by | Lifespan |
| --- | --- | --- | --- |
| `source_document` | content hash | importer, once | permanent — the evidence |
| `listing_fact` | listing + key + as-of | extraction | superseded, never deleted |
| `price_sqm` | development + source document | scanner | current row + `price_sqm_history` |
| `research_document` | kind + key (city slug, developer) | research jobs | superseded, dated |
| `synthesis` | listing + inputs hash | synthesis | regenerated when inputs change |
| `publish_receipt` | tenant + version | sync | permanent — what was served, when |

Design rules:

- **Nothing is deleted, only superseded.** A price that changed is history, and the
  freshness gate (§9) needs to know when a fact was true.
- **Every fact carries `as_of` and its `source_document`.** Provenance is a column,
  not a convention.
- **The store has no presentation.** No HTML, no CSS, no prose in a fact table.
- **The store is not tenant-scoped.** It holds the catalogue once; tenancy is a
  property of the *copy*, not of the fact. Casamigo and any future site selling the
  same development read the same record.

#### The sync contract

- One writer per tenant copy, so two processes cannot interleave.
- Sync is idempotent and keyed by `(tenant, record, version)`; a re-run produces no
  change.
- A failed sync leaves the previous copy intact and records the failure. A tenant
  never serves a half-written catalogue.
- The copy records which store version produced it (the `publish_receipt`), so
  "what is Casamigo serving and from which facts" is always answerable.

#### What this explicitly rejects

- **A central DB read at render.** Blocked by the tenant model; would need every
  Worker rewritten and would breach tenant isolation.
- **Payload as the system of record.** It is the *serving* layer for one tenant. If
  it were also the record, every new consumer would need a Payload-compatible
  writer and the catalogue would exist once per tenant.
- **Per-tenant copies of the pipeline.** The extraction runs once, centrally; only
  the output is copied.


---

---

## 7. Why this is cheaper and more maintainable

### Calls

| Scenario | Today | With this design |
| --- | --- | --- |
| City market refreshed | 365 memos rewritten | 6 city jobs |
| Developer researched | folded into each memo | 219 jobs monthly, reused |
| Unit-type positioning | written by a model per memo | computed, 0 calls |
| One listing's price updates | full memo regenerated | 1 synthesis call |
| Nothing changes | timers still fire | nothing runs |

The 365-listing, two-call-per-memo sweep (~730 calls) becomes:

- 6 city runs per week,
- 219 developer runs per month,
- one synthesis call per listing **when that listing's evidence changes**.

### Deletable frontend code

Once synthesis returns plain prose and the research documents are shared:

- `memo-voice.ts` (163 lines) — deleted; no emoji or template headings to rewrite.
- `memo-sections.ts` (216 lines) — deleted; sections arrive keyed, not as a
  document to be split.
- `image-kind.ts` (126 lines) — deleted from the render path; classification is
  written to `sourceKind` at import.
- Most of the `!important` overrides in `site.css` — deleted; no inline styles to
  beat.

That is ~505 lines removed rather than 500 more added. This is the explicit goal:
**the frontend renders, it does not repair.**

---

---

## 8. Extraction: three jobs, not one

This section is written to be executed, not admired. It records the measured state,
the split that must be respected, and the order to work in.

### 8.1 Measured state (2026-12-01)

`product_attributes` holds 33 distinct keys. Five of them carry raw HTML with the
generator's presentation baked into the value:

| Attribute | Listings | What the value contains |
| --- | --- | --- |
| `hoa-estimation-html` | 333 | HTML + inline styles |
| `closing-costs-html` | 332 | HTML + an **embedded `<script>` calculator** |
| `introduction-html` | 285 | HTML |
| `investment-memo` | 275 | HTML + emoji headings + inline styles |
| `financing-plans-html` | 183 | HTML |

**1,148 attribute values in total.** The consequence is not merely coupling: the
design layer is *blocked*. 332 listings each store their own copy of the same
JavaScript calculator inside a data field, and the frontend injects it back with
`RichBlock`, which re-creates `<script>` tags at runtime. No design change to how
closing costs look is possible without rewriting all 332 values.

**One extraction engine is already dead and does not need migrating.**
`price_updater.py` produced per-listing price tables and was replaced by
`price_sqm` (price per m² by unit type) plus the developer's own sheet. It is not
part of the E0–E5 work: there is nothing to type, because there is no per-listing
price table in the target design. See §1.3.

Mixed with these are attributes that are already fine — `amenities` (357, plain
text), `neighbourhood-pois` (352, JSON), `price-per-sqm-by-typology` (229, JSON),
`bedrooms-min`/`max` (263/265, numbers), `price-from` (232), `delivery-status`
(346, text). The problem is not the storage. It is that there is no contract saying
which attributes are typed data and which are documents.

### 8.2 The three jobs that must stay separate

Merging these is how the original pipeline became unmaintainable. They have
different triggers, different failure modes, and different inputs.

**1. Document extraction — deterministic, per listing, re-runnable.**
Read a price sheet or brochure and pull the numbers: price, unit mix, m², HOA,
delivery date, financing plans, closing cost line items. Rule-based where the
source is structured; model-assisted only for reading, never for deciding. Output
is typed values. Re-running it must be safe and idempotent.

**2. Asset classification — per asset, once, independent.**
Is this image a photograph, a render, a showroom, or a construction photo? Written
to `media.sourceKind` at import. It has nothing to do with prices and must be
re-runnable on its own; today `sourceKind` is empty on all 3,223 media records and
classification happens at render instead, which is why `image-kind.ts` exists.

**2b. Media is a pipeline in its own right, not a field.**
A listing is roughly a third images, and the media path has its own store, its own
failures and its own consumers (§6.5). What it must own:

| Concern | Today | Target |
| --- | --- | --- |
| Bytes | R2 (`helloada-casamigo-media`), copied per tenant | one bucket, referenced not copied |
| What it is | `sourceKind` empty; guessed at render | classified once at import |
| Alt text | locale table, often absent | required for every published image |
| Dimensions | present (`width`, `height`) | preserved; used for layout without shifting |
| Unanalysed | 661 of 3,223 never analysed | known, and treated as "unknown kind", not "photograph" |

Rules, matching the rest of the design: media records live in the store keyed by
content hash so one photograph used by two listings is stored once; classification
is re-runnable independently of price extraction; and a tenant copy references the
image rather than owning a second upload. `image-kind.ts` disappears from the
render path when `sourceKind` is populated, exactly as `RichBlock` disappears when
facts are typed.

**3. NOT extraction: turning facts into prose.**
That is synthesis (§6.4). The moment extraction owns writing, it starts making
judgement calls and inherits the failure mode of the memo generator. Keep it out of
this pipeline entirely.

### 8.3 The dependency graph (enforce this)

| Trigger | Re-runs | Must not re-run |
| --- | --- | --- |
| Design change | nothing | extraction, research, synthesis |
| New price sheet for one listing | that listing's extraction, then its synthesis | research (city/developer unchanged) |
| New city brief | synthesis for that city's listings | extraction entirely |
| Developer re-researched | synthesis for that developer's listings | extraction, city research |
| Image reclassified | `sourceKind` only | numbers, research, prose |
| Anything | nothing else | — |

If an implementation cannot be made to respect this table, the layering is wrong.
This table is the acceptance test for the architecture.

### 8.4 Target contract for the five HTML attributes

The point is to delete `RichBlock` and the `!important` overrides, not to move them.
Each becomes typed values; the page renders them.

```
hoa:        { monthly: number, currency: string, sourceQuote: string, asOf: date }
closing:    { items: [{ label, amount, currency }], totalOneTime: number,
              estimatedPercentOfValue: number, recurring: { label, amount, currency },
              notes: string, asOf: date }
financing:  { plans: [{ label, downPercent, terms, notes }] }
intro:      plain prose, no markup
memo:       superseded by synthesis (§6.4) — do not migrate, retire
```

The closing-costs **calculator is not data**. It is one presentational component:
given `items`, a unit selector and a price, it computes the totals. Storing 332
copies of a program in the database is the defect; a single component is the fix.

`closing-costs-html` is the hardest and the highest value: it is the only one with
executable content, and the only one where the page currently injects script.

### 8.5 Migration sequence

Do not start with the fleet. Each phase has a gate.

**E0 — contract.** Write the typed shapes above and the nullability rules. No data
changes. Review before anything runs.

**E1 — dual write, read old.** Extraction writes both the typed field and the
existing `-html` field for new or updated documents. The page keeps reading the old
one. This proves extraction without risking a single page.

**E2 — one listing, typed read.** Point the page at the typed fields for one fresh
listing (Serenata: price sheet 11 days old). Delete `RichBlock` for that listing's
closing costs and use the component. Acceptance: identical figures on screen, no
inline styles in the DOM, no script tags, no console errors.

**E3 — the design-freedom test.** Change the closing-costs presentation. If that
requires touching data, E2 is not done. This is the only test that proves the
decoupling is real rather than declared.

**E4 — batch backfill.** Re-run extraction over the catalogue in measured batches
(10–20), comparing old and new values field by field. Any mismatch is a finding,
not noise. Only after a clean batch does a full backfill make sense.

**E5 — retire.** Drop the `-html` reads, then the columns. Not before E3 has passed
for every attribute being retired.

### 8.6 Traps that already cost time

- **`RichBlock` re-injects `<script>` tags deliberately.** It is not decorative; the
  closing-costs calculator depends on it. Removing it before the calculator is a
  component will silently break 332 listings.
- **Attributes are localised.** Prose fields live in `product_attributes_locales`
  keyed by `_parent_id` + `_locale`; numeric fields live on `product_attributes` as
  `value_number`, with `value_type` as the discriminator. A migration that ignores
  the locale table will drop Spanish.
- **`investment-memo` is at 275 of 360** — the field is sparse, so any "all listings
  have a memo" assumption is false. The synthesis replacement must handle absence.
- **Do not migrate the memo.** It is being replaced by synthesis. Migrating its HTML
  would preserve the thing this design exists to remove.
- **Re-running extraction must be idempotent.** The current pipeline appends and
  overwrites; before backfill, prove a second run of the same document produces
  byte-identical output.

### 8.7 Acceptance for this section

- [ ] No attribute value contains `<script>`.
- [ ] No attribute value contains `style=`.
- [ ] The page renders every listing field from typed values, with `RichBlock`
      deleted rather than bypassed.
- [ ] Closing costs are computed by one component, not by 332 stored programs.
- [ ] A design change to any extracted field touches no data.
- [ ] `media.sourceKind` is populated for every asset, and `image-kind.ts` is gone
      from the render path.

---

---

## 9. Freshness: the gate

Independent of the module split, and buildable first.

**The rule:** the analysis has exactly as much standing as the evidence under it.

| Evidence age | Behaviour |
| --- | --- |
| Under 90 days | Full analysis, verdict, rating, as today |
| 3–12 months | Analysis stands, every figure stamped with its date, verdict reads as a position *as of* that date |
| Over a year, or no dated sheet | **Verdict and rating withdrawn.** The page states it cannot assess this listing until a current price exists, and invites the reader to request one |

Rationale: a rating is a claim about the present tense. It cannot survive a
two-year-old input. Today 171 listings carry a rating on evidence that is missing
or over a year old (74 stale, 97 absent, of which 84 rated), which means roughly
four in ten published listings assert a judgement they cannot support.

This is also commercially useful: those listings become a reason to contact, not a
silent liability.

Implementation: one predicate over `price-list-updated`, applied to the verdict,
the rating and the synthesis together, so they cannot disagree about how much they
know. The page needs a defined "no verdict" state.

---

---

## 10. Build and test before migrating

The whole point of this document is that the pipeline is defined and proven
**before** the 365 listings are touched.

### Phase 0 — define the contract

- Write the four document shapes: `CityBrief` (exists), `DeveloperProfile` (new),
  `AssetFacts` (typed from current attributes), `Synthesis` (plain text).
- Write the key rules: city by slug, developer by normalised name, listing by slug.
- No code runs. The contract is reviewed before anything is generated.

### Phase 1 — one listing, end to end

Pick one listing with a **fresh** price sheet (Serenata is a candidate: 11 days
old). Build the full assembly for it, in a branch, with the repair layers
deleted rather than bypassed.

Acceptance:

- the page renders every section with no `memo-voice` and no `memo-sections`,
- the synthesis call returns plain prose and is stored separately from the facts,
- the verdict is computed, not written,
- the page states the `as_of` of each research document it used,
- no inline styles survive into the DOM,
- no console errors, no hydration mismatch, no overflow, at 1440 and 390.

### Phase 2 — the gate, on real evidence

Apply the freshness rule across the whole catalogue **without regenerating
anything**. This is a read-only change and can ship on its own.

Acceptance: the 171 listings on stale or absent evidence show the "cannot assess"
state; the 96 fresh ones are unchanged.

### Phase 3 — three listings, three shapes

One where all research exists, one where the developer is unknown, one whose price
sheet is stale. Prove the missing-input paths — a section that cannot be built is
absent and the page says so, rather than being filled with generic prose.

### Phase 4 — batch regeneration, measured

Regenerate a small batch (10–20 listings) through the new pipeline. Compare
against the current memos for: correctness against source, absence of invented
figures, absence of template phrasing. Record the call count and wall time.

Only after this does a fleet migration make sense.

### What must be proven before Phase 4

- [ ] One listing renders with the repair layers deleted.
- [ ] The gate is live and correct on 171 listings.
- [ ] Missing-input paths degrade honestly.
- [ ] `pulse_metrics` coverage is measured; listings without a cohort are known.
- [ ] A measured comparison shows the new synthesis is not worse than the current
      memo at the same job.
- [ ] The call count per refresh is recorded and is lower than today's.

---

---

## 11. Order of work (read this first after compaction)

Four independent tracks (§5 is the measured state they respond to). They are not
equally urgent, and the biggest one is not the hardest one.

### Why this order

**The measurement is done (§1.3) and it changed the order.** The import graph is
repairable in days. The thing that is actually broken is that **nothing
schedules the path from a document to a published page**, and that **the public
URL never moved off the Webflow snapshots** (§5). Those two facts, not code
quality, set the sequence.

**Publishing comes first, because the redesign is not live.** 361 static
snapshots in `public/property/` shadow the React page. Every release receipt so
far is accurate and every one of them verified the `noindex` preview route. Until
the snapshots are retired and the real route serves the real page, nothing else
in this document reaches a customer. This is days of work and it unblocks
everything.

**The store comes second, because it already exists.** `mcp/data/mcp_catalog.db`
is 394 MB, 46 tables, live, and covers 408 of 468 Casamigo listings. §6.5 was
written as if the store had to be designed from nothing. It does not: the job is
to make it the record, give it a scheduled path, and publish from it. Designing
a *new* store would waste the only working part of the system.

**Deleting the dead branch comes third, because it is what makes pricing look
hard.** `price_updater` is 3,695 lines that nothing calls, and it is the reason
the price story reads as complicated when the live path is one column of
`price_sqm` plus the developer's own sheet. Removing it, and the
`price_observations` table it fed, converts a "pipeline to be rebuilt" into a
table and a link. That is a day and it changes how the rest of the work feels.

**The contract is fourth, not first.** It is still important — the 1,148 HTML
values, the 332 embedded calculators, the semantics that make `RichBlock`
necessary. But it does not block serving a correct page, and putting it first is
part of why two attempts stalled: a large, invisible refactor with no shipped
result.

**The gate ships whenever it is ready.** It fixes an active honesty defect on 171
listings and is independent of everything else. Do not let it wait.

**Editorial is a separate track and can run in parallel.** It touches no listing.

### The order

```
TRACK P — PUBLISH (highest value, ships first, no legacy work)
P1. ROUTE      retire public/property/ snapshots; /property/<slug>/ serves the
               React page. Verify against the PUBLIC url, not /preview.   (§5.2)
P2. SHEET      store the stable /doc/price-list route for all 329 listings and
               sign at request time; stop storing exp=/md5= in a content field. (§5.3)
P3. GATE       freshness rule live: 171 listings lose an unsupportable claim. (§9)

TRACK S — STORE, DELETE, SCHEDULE (the actual modernisation)
S1. RECORD     mcp_catalog.db becomes the named record: schema, keys, as_of,
               provenance. Not a new database.                           (§6.5)
S2. PUBLISHER  scheduled store → tenant D1 publish, idempotent, receipted.
               Replaces the manual ops/ scripts.                          (§6.5)
S3. DELETE     remove price_updater (3,695 lines, dead) and its legacy tables,
               including price_observations. Nobody revives it.            (§8)
S4. CONTRACT   typed facts; retire the -html attributes; delete RichBlock.
               E0→E5.                                                    (§8.5)

TRACK E — EDITORIAL (parallel, no listing risk)
E1. SEAM       brief takes --tenant/--adapter; EDITORIAL_ADAPTERS is read.
E2. ADAPTER    payload adapter, proven on one article.
E3. STATE      site-agent-api documented as state.

TRACK C — CONTENT QUALITY (last, and only after the above)
C1. SYNTHESIS  per-listing prose from typed facts + shared research.
C2. RESEARCH   developer profile; city brief consolidated.
C3. DESIGN     rebuild against typed facts. Delete memo-voice, memo-sections,
               image-kind.
```

Tracks P, S and E are independent and can run in parallel. P is first because it
is the shortest path to a customer-visible improvement, and S3 (delete the dead
engine) is the cheapest step in the whole document — do it first if you want an
immediate sense that the complexity is going down rather than sideways.

### The two acceptance tests for all of it

> **1. Change the visual presentation of any field. If that requires touching
> data, running extraction, or regenerating a listing, the architecture is not
> done.**
>
> **2. Make a small change to one listing page. Count the repositories you had to
> open.** If the answer is more than one, the architecture is not done.

The first test catches repair layers. The second catches the thing that actually
froze this project: every change costing a tour of five codebases.

### What I must not do

- Do not add a compensating layer in the frontend for an upstream defect. Every one
  added so far has had to be deleted later.
- Do not migrate the fleet before one listing works end to end with the repair layers
  **deleted**, not bypassed.
- Do not regenerate 365 listings to test a pipeline change. Use one, then ten.
- Do not let a clean-looking page hide stale evidence. The gate is not optional.

---

## 12. Implementation plan

The tickets. §11 gives the order and the reasoning; this is the same work
sequenced so each row can be opened, finished and closed.

§11 gives the order. This section is the same work as tickets, in the sequence
they should ship, with the acceptance check that closes each one. Every item is
independently releasable.

### P — publish (the customer-visible win, 1.5–2 weeks)

| # | Work | Acceptance |
| --- | --- | --- |
| P1.1 | Point `/property/<slug>/` at the React page for one real listing on the public origin | `curl https://www.casamigo.net/property/<slug>/` returns `lu-chapter` markup, both locales |
| P1.2 | Verify that listing at 1440 and 390: no console errors, no hydration mismatch, no overflow, price panel present | screenshots + console clean |
| P1.3 | Delete `public/property/` and `public/es/property/` in one commit | repo drops ~190 MB; `git revert` restores |
| P1.4 | Verify 10 listings across 3 cities on the public origin, both locales | no 404, no empty page |
| P1.5 | Remove or keep `/preview/listing/`; either way it stops being the only surface | one route, not two |
| P2.1 | Stable `/doc/price-list` route signs and redirects at request time | it cannot expire; a fresh listing and an old one both resolve |
| P2.2 | Store the stable route for all 329 listings; never store `exp=`/`md5=` | 0 stored signed URLs remain |
| P2.3 | Three honest sheet states: available, lapsed (with its date), never had one | a lapsed sheet never reads as "no pricing" |
| P3.1 | Freshness predicate over `price-list-updated` | 171 listings show "cannot assess", 96 fresh unchanged |
| P3.2 | "No verdict" component + a route to request a current price | the state renders honestly and offers a next step |

**P ships a better page to every visitor without touching the legacy pipeline.**
This is the answer to "frozen by complexity": one track that is nothing but value.

### S — store and schedule (the real modernisation, ~4 weeks)

| # | Work | Acceptance |
| --- | --- | --- |
| S1.1 | Name `mcp_catalog.db` as the record in the repo map; document its tables, keys, `as_of` | §2 and §6.5 point at it; no second store |
| S1.2 | Fix identity: `aak-g01-tulum` → `aak-g01`. Persist the mapping, stop suffix-stripping at runtime | 468 of 468 listings resolve to a `developments` row |
| S2.1 | One publisher: store → tenant D1, idempotent, keyed `(tenant, record, version)` | re-running produces no change |
| S2.2 | Publish receipts, written to the store | "what is Casamigo serving and from which facts" is answerable |
| S2.3 | Retire the `ops/` readers of the frozen Webflow export | 0 `ops/` scripts read `/mnt/storage/casamigo-export` |
| S3.1 | Delete `pipeline/price_updater.py` and its `orchestrator.py` entry | 3,695 lines gone; no Qdrant requirement remains. Only `tests/test_delta_perc_regressions.py` imports it — that test goes with it |
| S3.2 | Drop `price_observations` and its backfill script; `price_sqm` is the price record | one price table; `price_sqm` written by the scanner |
| S4.1–S4.6 | Typed facts, E0→E5 (§8.5) | no `<script>` or `style=` in any attribute; `RichBlock` deleted |

**S is where "clean pipeline writing to a DB that feeds Casamigo, other sites and
MCP" becomes true** — and most of it is wiring an existing store to an existing
publisher, not building either.

### E — editorial (parallel, ~1 week)

| # | Work | Acceptance |
| --- | --- | --- |
| E1.1 | `build_editorial_brief.py` takes `--tenant`/`--adapter` | no tenant or adapter literal in the file |
| E1.2 | `EDITORIAL_ADAPTERS` read by the launcher | changing it changes dispatch |
| E2.1 | `payload` adapter against `/api/helloada/*` | one article published to a Casamigo route |
| E3.1 | `site-agent-api/README.md` saying it is state | backup list documented |

### C — content quality (only after P ships, ~3 weeks)

| # | Work | Acceptance |
| --- | --- | --- |
| C1.1 | Synthesis: plain prose from typed facts + shared docs, stored separately | no markup, no headings, no inline styles |
| C1.2 | Regenerate on input change, not on a timer | a no-op run produces nothing |
| C2.1 | Developer profile as a shared keyed document | one description per developer, reused |
| C2.2 | Consolidate city brief into the store | one source, one `as_of` |
| C3.1 | Delete `memo-voice.ts`, `memo-sections.ts`, `image-kind.ts` from the render path | ~505 lines gone, page still renders every section |

### What to do this week

Two things, both small, both reversible:

1. **P1.1 / P1.2 — verify the React listing page on one real public URL.** That
   single check tells us whether the redesign ships in days or whether there is a
   blocker nobody has seen. No decision, no contract, no legacy work.
2. **S3 — delete `price_updater`.** One day, and it removes 3,695 lines of the
   reason pricing looks hard. Do it while P1 is being verified; they do not
   touch.

---

---

## 13. Pages and design are a separate pipeline

This is the other half of the architecture, and it must be decided now rather than
discovered later. Content research and page/design generation are **not the same
pipeline**, and coupling them is how the previous attempt became unmaintainable.

### The rule

> **Research produces documents. Design produces a layout that knows how to render
> documents. Neither one triggers the other.**

A listing page is a fixed, hand-built React component. It is not generated per
listing, and it must never be. What varies between listings is **which sections
have data**, never the page's structure, styling or behaviour.

```
   content pipeline                     design pipeline
   ─────────────────                    ───────────────
   research  →  documents               component  →  renders documents
   computation → numbers                layout     →  decides where they sit
   synthesis →  prose                   gate       →  decides what is shown
              │                                       ▲
              └─────────── assembly ──────────────────┘
                        (at render, read-only)
```

### Why this separation is required

1. **A design change must not cost 365 regenerations.** If the page were generated
   from research, every layout tweak would invalidate every listing. Instead a
   layout change is one commit to one component, and all 365 listings pick it up at
   render.

2. **A content refresh must not risk a layout change.** When a price sheet updates
   and synthesis re-runs, the page must be byte-identical in structure. Only the
   prose changes. If the two are coupled, a routine content update can ship a
   visual regression, which is exactly the class of failure that erodes trust in
   the pipeline.

3. **Design decisions belong to a human.** The generated site work already learned
   this: the design brief policy explicitly forbids manufacturing claims,
   testimonials or destinations, and restricts generation to rearranging validated
   facts. A listing page is a designed artefact with a fixed composition — the
   sticky media rail, the chapter order, the verdict's axis. Those are choices, not
   outputs.

4. **Debugging requires a stable frame.** When something looks wrong, the question
   must be "is the data wrong, or the styling?" If both are generated together,
   that question has no answer, and every defect is a two-codebase investigation.

### What the design layer owns

- The component tree for a listing: hero, fact rail, verdict, spread, chapters,
  caveats, footer.
- Which section renders when data is present, and the explicit **empty state** when
  it is not (this is what makes the gate of §9 possible).
- All typography, spacing, colour, responsive behaviour and motion.
- The assembly order: which research document or derived value feeds which
  section.

### What the design layer must not own

- Any business rule that decides *what is true* rather than *how it looks*. The
  freshness gate, the cohort positioning, the "cannot assess" condition — these are
  computed and passed in, not decided in a component.
- Any repair of upstream output. If synthesis returns plain prose and research
  returns typed documents, the page has nothing to repair. A component that
  rewrites, re-headings, re-parses or re-styles its input is a signal that the
  contract upstream is wrong, not a place to add a fix.
- Any per-listing generated markup. No generated HTML, no inline styles, no
  per-listing CSS.

### The one place they meet

The **assembly** in §6: at render, the page reads the listing's facts, the shared
research documents, the computed verdict, and the synthesis prose, and lays them
out. This is a read. It has no side effects, no generation, and no knowledge of how
any of those documents were produced.

That is what makes the two pipelines independently replaceable: the content
pipeline can be swapped for a different generator without touching a component,
and the design can be rebuilt without regenerating a single listing.

### Acceptance for this separation

- [ ] A listing page renders correctly with the content pipeline entirely mocked by
      fixtures.
- [ ] Regenerating a listing's synthesis changes only prose — the DOM structure,
      class names and section order are identical before and after.
- [ ] A design change ships without invoking any research or generation.
- [ ] No component contains a rule that belongs to the content pipeline, and  no
      content pipeline code contains presentation decisions.

---

---

## 14. The restructure, done once

This is the part that answers "make it clean and manageable". It is deliberately
small: renaming, moving, and deleting. No new system.

### 14.1 The target

```
PLATFORM      site-agent          how content becomes a site; the runtime
WRITER        editorial           brief in, article out, adapter to a destination
RESEARCH      content-platform    where evidence comes from (renamed, see below)
TENANT        casamigo-web        one site: design, composition, content
STATE         site-agent-api      runtime data, backed up, never a codebase
```

Each has one job and one reason to change. Content never moves upward into the
platform; design never moves upward into the writer.

### 14.2 The moves

**A. Rename `content-platform` to what it is.**
It is a research and import repository. It currently suggests it is *the* content
platform, which is why its Wix work and its Casamigo imports look like they belong
together. Candidate names: `market-research`, `content-sources`. Do the rename
once; every path that references it is already environment-configured.

**B. Split the two jobs inside it, as directories first not repositories.**
`editorial-briefs/` (Wix, weekly) and `listing-imports/` (Casamigo). A repository
split can wait; the directory boundary is what stops a Wix change touching a
Casamigo import. If they later diverge in cadence and ownership, split the repo
then.

**C. Finish the editorial dispatch seam.**
- `build_editorial_brief.py` takes `--tenant` and `--adapter` instead of writing
  `susimacdonald` / `wix_blog` as literals.
- Wire `EDITORIAL_ADAPTERS` to `Registry` — it is currently exported and unread.
- Implement the `payload` adapter, already documented in the registry, against
  the `/api/helloada/*` bridge. This is what makes "any site" true.

**D. Document `site-agent-api` as state.**
It is not a repository and never will be. Give it a README stating what it holds,
what must be backed up (`tenants.json`, each `tenant.env`), and that tenant
checkouts inside it are disposable clones.

**E. Retire the listing memo generator, do not refactor it.**
`generate_investment_brief.py` is replaced by §6.4 synthesis. Migrating its HTML
(§8.4) would preserve the thing this plan removes.

**F. Delete `price_updater` and its tables.** It is already replaced (§1.3):
`price_sqm` carries price per m² by unit type, and the developer's own sheet is
shared instead of a drawn table. `pipeline/price_updater.py` (3,695 lines), its
entry in `orchestrators/orchestrator.py`'s script list, the Qdrant dependency it
implies, and `price_observations` with its backfill script all go. This is the
cheapest step in the document and the one that most reduces the sense of
complexity, because it is 3,695 lines of the impression that pricing is hard.

### 14.3 What stays separate, and why

**Listings are not articles** (§2.3). Editorial writes articles for Wix now and
other sites later. Listings keep their own pipeline, contract and gate. They may
converge later — when they do, a listing arrives as a brief shape plus a `payload`
adapter, not as a fourth system.

### 14.4 Order, and what must not happen

1. Rename and split directories (14.2 A, B). No behaviour change.
2. Finish the dispatch seam (14.2 C). Articles only; listings untouched.
3. `payload` adapter, proven on one article for a Casamigo route.
4. Document state (14.2 D).
5. Delete `price_updater` and its tables (14.2 F) — independent, and cheap.
6. Then the listing work in §11.

**Must not happen:** moving listing generation into `casamigo-web` (each site
would then carry its own pipeline); adding a second editorial system for Casamigo;
or a bulk repository reorganisation before one article has been published through
a non-Wix adapter.

### 14.5 Acceptance

- [ ] No script hardcodes a tenant or an adapter id.
- [ ] `EDITORIAL_ADAPTERS` is read by something.
- [ ] One article publishes through the `payload` adapter to a Casamigo route.
- [ ] A Casamigo import change does not touch a Wix editorial file, and the reverse.
- [ ] `site-agent-api` has a README saying it is state.
- [ ] Nothing in the tenant repository generates content.
- [ ] `price_updater.py` and `price_observations` are gone, and `price_sqm` plus
      the developer's sheet are the only price sources.

---

---

## 15. Scale, effort, and what runs meanwhile

Two questions a plan has to answer and this one did not: how big is the rebuild,
and what serves readers while it happens.

### 15.1 Effort, revised after measuring

The first version of this table priced a rebuild of things that turned out to
already exist (the store, the scanner, the identity map) and did not price the
things that actually cost the team time (the blocked public route, the expired
sheet links, the dead engine still in the tree). Revised:

| Work | Track | Scope | Effort |
| --- | --- | --- | --- |
| Cycle measurement | — | 45 references classified | **done** |
| Store | — | already exists, 394 MB, live | **done** |
| Scanner | — | already runs daily | **done** |
| P1 Publish the public route | P | verify React route publicly, delete 645 snapshots | **3–5 days** |
| P2 Share the price sheet | P | 329 listings on the stable route; three honest states | **2–3 days** |
| P3 Freshness gate | P | one predicate, one empty state | **2–3 days** |
| S1 Name the store as the record | S | schema keys, `as_of`, provenance | **2–3 days** |
| S2 Scheduled publisher | S | store → tenant D1, idempotent, receipted | **3–5 days** |
| S3 Delete `price_updater` + legacy tables | S | 3,695 lines dead; `price_sqm` is the record | **1 day** |
| S4 Typed facts, E0→E5 | S | 1,148 HTML values, retire `RichBlock` | **1–2 weeks** |
| E1–E3 Editorial | E | seam, `payload` adapter, state doc | **1 week** |
| C1 Synthesis | C | per-listing prose from typed facts | **1 week** |
| C2 Research | C | developer profile, consolidate city brief | **1 week** |
| C3 Design rebuild | C | delete 505 lines of repair, rewire | **1 week** |

**Track P is 1.5–2 weeks and is the whole customer-visible win.** It requires no
legacy work, no contract, and no rebuild. If only one thing is done from this
document, it should be P.

**Track S is roughly 3 weeks** and is the real modernisation. Inside it,
**S3 is one day and buys the most relief per hour**: deleting a dead 3,695-line
engine does not make the site better, but it makes the project feel smaller, which
is the actual problem being solved.

**Track C is 3 weeks and should not start until P has shipped**, because C
improves pages that currently nobody sees.

Total, honestly: **about 8 weeks of work, but the first meaningful release is
inside two weeks** rather than after all of it. That ordering is the point.

### 15.2 What was over-estimated, and why it matters

Three of the eight original rows were work that already exists, and one of them
(the per-listing price engine) was already **deliberately abandoned** rather than
merely unfinished. That is worth recording, because it is the same error that
stalled the two previous attempts: **the system is assumed to be in worse
condition than it is, so the plan starts by rebuilding what works, and stops.**

The parts that work, measured: the store (394 MB, 46 tables), the scanner (626
roots, running today), extraction (2,576 documents), document classification
(11,432 typed), price per m² by unit type (412 developments, 752 under 90 days),
identity (408 of 468 listings resolve), and the city brief (13 briefs, updated
2026-11-30).

The part that is dead — `price_updater` — should be deleted, not rebuilt. It was
replaced on purpose because it was slow, expensive and unreliable, and the
replacement is both cheaper and more honest: unit-type pricing plus the
developer's own sheet.

### 15.3 What serves readers during the rebuild

Today readers are served by 361 Webflow snapshots (§5.2). That is the current
state, and it is the thing P1 changes. The sequencing therefore has to be careful
in a way the earlier draft did not acknowledge:

- **P1 must be verified on one public URL before the snapshots are deleted.** Not
  a flag, not a preview: a real listing on the real origin, checked at 1440 and
  390 in both locales.
- **P2 can ship independently.** Dead price links hurt whether the page is a
  snapshot or React.
- **P3 is a read-path change** and is safe on either surface.
- **S and C happen behind the page**, in the store and the publisher, and change
  no URL.

**The ordering exists so there is no moment where listings are half-migrated.**
At every stage the site serves either the old shape or the new shape, never a
mixture of both at the same URL.

### 15.4 Rollback

Each step is reversible, with **one exception that must be planned rather than
assumed**:

- **P1 (deleting the snapshots) is reversible, because they are in Git.** Revert
  the commit and `public/property/` returns. This is the reason to delete them in
  Git rather than from the build.
- Store and sync: the store is additive. Stop publishing and the tenant keeps its
  last copy, which is the previous version by construction (§6.5).
- Typed facts: dual-write (§8.5 E1) means the `-html` fields stay populated until
  E5, so a rollback is a read-path change, not a data recovery.
- Design: it is one branch of one repository. Revert the merge.
- Gate: it is a predicate. Turning it off restores the previous behaviour exactly.

The one irreversible step is E5, retiring the `-html` columns — which is
deliberately last and gated on E3 passing for every attribute.

---

## 16. Open questions

1. ~~**Cohort coverage.**~~ **Partially answered:** `market_snapshots` holds 3,431
   rows and `pulse_metrics` is populated per city. Still to measure: how many of
   the 365 published listings match a cohort row for their unit type. Run before
   the gate (§9) ships, because it decides how many listings get "cannot assess"
   rather than a verdict.

2. **Developers that cannot be researched.** 219 developers, many emerging with no
   verifiable footprint. The profile must represent "unknown" as a first-class
   state, not as silence that reads like approval.

3. ~~**Who owns the generator.**~~ **Resolved (2026-12-01):** it is Casamigo's own
   and is not shared. `generate_investment_brief.py` lives in `content-platform`
   and is called only for Casamigo listings. Editorial (the shared writer) writes
   articles, not listings, and will not absorb listings until its adapter registry
   is proven. Refactor or retire it freely.

4. **Asset fact contract migration.** Several attributes are HTML blobs with
   embedded scripts. Converting them to typed values is an importer change with its
   own risk. It can be phased: render the HTML blobs for now behind one component,
   and type them later — but the target must stay typed, or the frontend keeps
   needing `RichBlock` and its overrides.

5. ~~**Where the research documents live.**~~ **Answered by §6.5:** they live in
   the store as `research_document` records keyed by kind and key, and are
   published into each tenant's D1 like every other fact. They are never copied
   into per-listing attributes, which is what created the staleness problem this
   design removes. Open sub-question: whether the city brief keeps its current
   market-desk endpoint as a second source, or is migrated wholesale.

6. **Bilingual.** Listings publish in en and es. Research documents are currently
   English with selected Spanish translations. Decide whether synthesis runs twice
   per listing (once per locale) or is translated from a single output, and record
   the cost difference.

7. **The rename in §14.2 A.** `content-platform` should become something like
   `market-research`. **Correction to an earlier claim in this document:** the
   rename is *not* free. Runtime is cheap — six PM2 processes, eight cron jobs and
   every venv shebang address `/REAIupdate` and `/MCP`, which are symlinks — but
   **16 code files hardcode `/srv/content-platform` as an absolute string**, and
   `/MCP` is referenced by every MCP process. Doing it properly means moving the
   directory, repointing two symlinks, fixing those 16 paths in one commit, then
   restarting PM2 and verifying. That is a window with a live service in it, not a
   trivial edit. The higher-value first move is fixing the hardcoded paths so they
   derive from `__file__`; after that the rename genuinely is cheap.

8. **Whether Casamigo articles go through editorial at all.** Casamigo has a journal
   (`CasamigoArticle`, `CasamigoJournal`). If those are to be written by the shared
   editorial system, the `payload` adapter in §14.2 C is the path, and it should be
   proven on a real Casamigo article rather than a test one.

---

---

## 17. What this explicitly does not do

- It does not regenerate every listing when the pipeline changes. Migration is a
  measured batch, then a decision.
- It does not introduce a new scheduler. City brief keeps its existing schedule;
  developer profiles get one monthly job; synthesis is event-triggered.
- It does not move business rules into the frontend. Every rule that can live where
  the data is created goes there.
- It does not treat "an LLM wrote it" as evidence that a section is current.

---

---

## 18. One-line summary

**The redesign is not live.** The public listing pages are 361 Webflow snapshots
committed to `public/`, and the React page — the memo chapters, the image
classification, all of it — only exists at a `noindex` preview URL. Shipping that
is the first job and it needs no legacy work (§5.2).

**There is no import cycle.** One real import, eleven lazy shared-utility imports,
and a shared `.env` file. `mcp/` already stands alone. The assumption that it
could not is what stopped two previous rebuilds (§1.3).

**The store already exists.** `mcp_catalog.db`, 394 MB, 46 tables, 408 of 468
listings mapped. It needs a name, a schedule and a publisher — not a rebuild (§6.5).

**The system is frozen because every change is expensive, not because anything is
broken.** The scanner, extraction and unit-type pricing all work. What makes a
change costly is 361 snapshots that block shipping, 3,695 lines of dead
`price_updater` still in the tree, 1,148 HTML values with a 505-line repair layer,
and a manual last mile (§1.3, §5).

**`price_updater` is dead and was replaced on purpose.** Price per m² by unit type
lives in `price_sqm` (412 developments, 752 under 90 days) and the listing shares
the developer's own sheet rather than drawing a price table. Delete the engine,
keep the replacement (§1.3, §14.2 F).

**Research is shared and slow; positioning is arithmetic; facts are extracted; only
the paragraph about this specific building is generated, and only when its inputs
change.** The frontend assembles these four things and repairs nothing.

**Design is a fixed component that renders whatever documents exist, and it is never
generated per listing.** Content and design are independent pipelines joined by a
read-only assembly, so a layout change never costs a regeneration and a content
refresh never risks a visual regression.

**One store as the record, one published copy per tenant.** Websites cannot read a
central database at render, so the store holds the truth and each tenant's D1 holds
a copy it serves. MCP reads the store; Wix is written to by an adapter.

**Five repositories, one job each.** Platform serves, editorial writes articles,
research produces evidence, the tenant owns one site, and state is state. Listings
keep their own pipeline until editorial's adapter registry is proven — at which
point they arrive as a brief shape and a `payload` adapter, not a fourth system.

