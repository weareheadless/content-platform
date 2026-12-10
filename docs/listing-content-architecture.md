# Casamigo content and site architecture

Status: **measured 2026-12-01/02 — plan revised against what is actually live.**
The project is frozen because every change is expensive, not because anything is
broken: the scanner, extraction and unit-type pricing all run. §5 records the
measured state, §1.3 records the corrections, §6 is why a reader cannot tell
what is live, and §7 is the four-system target. Nothing here has been migrated.

Five things in this document were wrong on the first pass and are kept visible
where they were corrected: the import cycle (§1.3), the price path (§5.1), the
price-sheet links (§5.3), the role of `/mnt/storage` (§5.3), and the scope of
susimacdonald (§5.5 — it is a listing consumer, not only the blog). Each was
wrong in the same way — reading a plausible artefact instead of the live path —
which is the argument for §6.
Written: 2026-12-01. Revised 2026-12-02 after the owner corrected five findings.
Scope: how content is produced, stored and rendered for the Riviera Maya listing
catalogue and the sites it feeds — casamigo.net and susimacdonald.com — and where
each part of that lives across the repositories on this host.

This document is both the plan and the map.

**If you are picking this up cold, read in this order:**

1. **§5** — what is actually live. The public listing pages are 361 Webflow
   snapshots; the redesign only reaches `/preview`, which is `noindex`. If you
   read one section, read this one.
2. **§1** — the cycle measurement, and the assumption it overturns.
3. **§7** — the target system in one page: four named things, where each lives
   today, and what has to survive for `reaiupdate` to die.
4. **§8.5** — the store. A central store as the record, each tenant's D1 as a
   published copy. A website cannot read a central database at render.
5. **§13** — the order of work, **§14** the tickets, and **§17** for effort
   and rollback.

The document exists in this shape because the pieces were spread across five
repositories and five filesystem paths, and the confusion is itself the cause of
the unmaintainability it describes. Its most useful evidence is that it was
written by someone with full access to the host who still got the system wrong
twice (§6) — which is why legibility is now a section, a rule and a track rather
than a tidy-up.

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
   changes (§10).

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
change**, which is why §5.2 (the snapshots) and §16.2 F (deleting the dead price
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
published copy. See §8.5 for the full contract.

Properties this must hold:

- **One store, one copy per consumer that needs one.** Casamigo and future sites
  read a published copy in their own D1 (§8.5); MCP reads the store directly; Wix
  is written to by an adapter. No consumer owns the *pipeline*, and no website
  queries the store at render.
- **Extraction produces data, never prose** (§10.2). Prose is a separate step with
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

Editorial writes **blog articles**, listings are **catalog projections**, and the
difference is real: they have different shapes, different gates and different
failure modes. That boundary is the reason listings were never merged into
`editorial`, and it still holds.

What changed: **the same catalogue feeds both.** Susimacdonald is not an
articles-only destination — it publishes 195 listings from `wix_service.py` as
well as its weekly blog. So this is a boundary between *content shapes*, not
between *sites*.

They are different problems and should not share a writer:

| | Article | Listing |
| --- | --- | --- |
| Input | research packet, a question | extracted facts + city brief + developer profile |
| Shape | prose, one voice, 700–1600 words | fixed chapters, keyed sections |
| Judgement | editorial angle | a verdict computed against a cohort |
| Currency | an article is about a week | a listing asserts a position now |
| Failure | it reads badly | it asserts something untrue |

An article may be a little stale and still be a good article. A listing with a
two-year-old price is not stale prose, it is a false claim (§11). That asymmetry is
why listings need their own pipeline, their own gate, and their own contract.

**But they share a consumer, and that is the important nuance.** Susimacdonald
receives *articles* (its weekly blog, EN + ES) **and** *listings* (195 published,
via `wix_service.py`) from the same catalogue. So "listings are not articles"
describes two content shapes and two gates — it does **not** mean two pipelines
feeding different sites. One pipeline feeds both sites; the differences are the
adapter, the shape and the freshness gate (see §5.5).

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

### 5.3 Price lists: the sheet is shared, and the link is a good design

**The design decision is correct and should be kept.** A listing does not draw its
own price table. It shows the developer's own sheet. That is honest (the developer
is the authority), cheap (no per-listing price parsing at render), and it is what
retired `price_updater`.

I got the failure mode wrong the first time, and the correction matters.

#### `static.casamigo.net` is a public origin, not internal storage

`/etc/nginx/sites-available/static.casamigo.net.conf` serves five immutable
`alias` blocks straight off `/mnt/storage`:

| Public path | Serves | Size on disk |
| --- | --- | --- |
| `/property-images/` | `/mnt/storage/reai_images_webp/` | 35 GB |
| `/floor-plans/` | `/mnt/storage/reai_floor_plans/` | 17 MB |
| `/unit-images/` | `/mnt/storage/reai_unit_images/` | 737 MB |
| `/assets/` | `/mnt/storage/reai_assets/` | 14 GB |
| `/documents/` | `/mnt/storage/reai_documents/` | 6.2 GB |
| `/videos/` | `/mnt/storage/reai_videos/` | 8.6 GB |

Verified: `/documents/aak/tabla-precios-y-disponibilidad.pdf` is **200, 114 KB,
`application/pdf`**. So **`/mnt/storage` is not internal scratch to be tidied —
it is the website's asset origin**, and those six trees are web roots. Treating
them as duplicates (§6.5 L6) was wrong and would have taken the site's images and
documents down.

It is also a **target of ingestion**: the scanner writes MediaMarkdown and WebP
into these trees, and the site reads them back at the same paths. So it is
simultaneously an ingestion sink and a publication origin. The correct name for it
is **the asset origin**, and it belongs in the target diagram (§7.1).

#### The price-list link is a good design that fails on missing data

`mcp/web/landing.py` serves `GET /dev/{slug}/doc/{doc_type}`, which 302s to a
freshly signed URL resolved **per request**:

> *"This is the PERMANENT address meant to be stored in CMS File fields. The
> signature and the underlying file are resolved per request, so when the scanner
> ingests a newer price list from Drive this URL immediately serves it — no CMS
> update needed."*

That is exactly the right shape and it should not be changed. The signature only
matters for the redirect target, which is short-lived by design.

**What actually fails is the lookup**, not the link. `document_redirect` calls
`catalog.freshest_document(slug, 'price_list')`; when the store has no `price_list`
document for that development it returns `404 No price_list document`.

Measured across all 284 stored `/MCP/` URLs:

| | Count |
| --- | --- |
| Points at a development **with** a `price_list` document → 200 | **7** |
| Points at a development with **no** `price_list` document → 404 | **277** |

And the cause is upstream of the link:

| | Developments |
| --- | --- |
| Have a `price_list` document in the store | 372 |
| Have a price-like PDF on disk but are **not** classified `price_list` | **49** |
| Have no price document at all | 354 |

So three separate defects, in order of size:

1. **403 of 775 developments have no `price_list` classified at all.** 49 of
   those have a price-looking file on disk that classification filed as `other`
   (naming variance: `CASA KA'A PRICE.png`, `USD - Mistiq Pedregal Price
   Avaliability - Unidades.pdf`, `PRICE CALCULATOR (1).pdf`, `Price List
   2026.png`).
2. **284 stored URLs, of which 277 point at a development with nothing to serve.**
   These are not broken links; they are links to a document that was never
   classified.
3. **A slug mismatch risk.** Stored URLs use CMS slugs
   (`01-xkaa-ocean-view-condos-pdc-entregado`) while documents are keyed by the
   development (`01-xkaa-ocean-view-condos-pdc`). Every one of the 284 currently
   resolves to a real `developments` row, but only because the slugs happen to
   match today.

#### The fix, in the right order

1. **Classify the 49 misclassified price sheets.** Re-run classification on
   `documents` where the name matches a price pattern. This is the actual fix and
   it is data, not code.
2. **Never store a URL to a document that does not exist.** `price-list-url`
   should be written only when `catalog.freshest_document(slug,'price_list')`
   returns something — or the page should render "no sheet published yet" (which
   is already the third state below).
3. **Resolve the slug once.** Store the development slug, or resolve CMS slug →
   development at write time, so the URL cannot drift.

**The page should render three states, not two:** sheet available (open it),
never published (say so plainly), and the scanner found one that failed to
classify (log it, and do not show a broken link). The current behaviour collapses
them into one sentence, which is the same honesty defect as the freshness gate
(§11).

**Acceptance:** every stored `price-list-url` resolves 200 from the public origin;
no `price-list-url` exists for a development without a `price_list` document; a
development with no sheet renders "not published yet", not a dead link.

### 5.4 What the human-visible state actually is

| Thing | State |
| --- | --- |
| Public listing pages | Webflow snapshots from 2026-11-02 |
| Redesigned listing page | works, `noindex` preview only |
| The price sheet | link design is right; 277/284 point at a development with no `price_list` classified |
| Price per m² by unit type | live — 412 developments, 752 under 90 days |
| Per-listing price tables | retired by design; `price_updater` dead, replaced |
| Memo / analysis | present in D1; the page cannot show the price panel |
| Scanner | running, 61 documents extracted today |
| Store → site | manual |
| Catalogue store | `mcp/data/mcp_catalog.db`, 394 MB, 46 tables, live |

Everything below is how to fix that list. Note what is **not** on it: the pricing
logic, the extraction, the store, the scanner. Those work.

---




### 5.5 Susimacdonald is a consumer of the same pipeline, not just the blog

This was missing, and it changes the shape of the project again. Susimacdonald is
not only where articles go. It is a **second published site receiving the same
catalogue in a different projection**, and its listing sync is currently chained
to a retired trigger.

#### What it receives, measured 2026-12-02

| Channel | Mechanism | Live? |
| --- | --- | --- |
| **Listings** — 195 published | `mcp/mcp_server/wix_service.py` → Wix CMS collection `real-estate-listings` | **live but stalled** |
| City guides | `reaiupdate/webflow/wix_city_guides.py` + weekly city brochures | live, Monday 07:30 |
| Weekly blog article (EN + ES) | `reaiupdate/wix_blog/` + the editorial brief | live, Monday 15:10 |
| Newsletter drafts | `mcp/scripts/weekly_newsletter.sh` → HubSpot | live, Monday 09:00 |

Verified: `https://www.susimacdonald.com/real-estate-listings` is 200 with **195
listing links**, each with real prices (`$3,500,000`, `$2,200,000`, …).

So susimacdonald is **a full listing consumer**, and the `wix` adapter is not a
future task — it exists (`wix_service.py` writes the collection through the Wix
Data API) and it has published 145 successful `sync_wix_listing` jobs.

#### The defect: its listing sync is chained to Webflow

`operations_service.py` triggers `sync_wix_listing` **only after a Webflow
publication**:

```python
# operations_service.py:2607
idempotency_key = f"wix-after-webflow:{dev_slug}:{revision_id}"
confirmation = wix_service.confirmation_token(dev_slug)
job_service.enqueue("sync_wix_listing", ...)
```

Webflow publishing last ran on **2026-09-07**. So the Wix listing sync has no
trigger. It has not been stopped deliberately — it has been starved.

And when it does fire it fails, for a related reason:

| `sync_wix_listing` | Jobs | Last |
| --- | --- | --- |
| succeeded | 145 | 2026-11-28 |
| **failed — `Original Wix writer returned empty copy; refusing a shallow replacement`** | **17** | **2026-12-02** |

So the adapter is refusing to overwrite a Wix listing with an empty body,
correctly, because the content it is being handed is empty. 195 listings are
live on susimacdonald against 365 published on Casamigo — **about 170 are
missing**, and the ones that are there are not being refreshed.

#### What this means for the architecture

It confirms the four-system target and adds a requirement to it:

> **Publication triggers must not name a retired consumer.** `wix` is a live
> consumer; `webflow` is not. A refresh for any consumer follows from a **catalog
> publication**, not from another consumer's publication.

That is the same rule as §7's one-owner-per-concern, applied to the trigger
graph rather than the import graph. Today the trigger graph has a dead edge
(`webflow → wix`) and a live consumer hanging off it.

**Acceptance:**

- `sync_wix_listing` is triggered by a catalog publication or a schedule, never by
  a Webflow revision.
- A refresh can be run and does not return "empty copy".
- The susimacdonald listing set is reconciled against the published catalogue, with
  the difference explained rather than silently missing.


### 5.6 The susimacdonald MVP: what was found and what is built

This is now the first build, because susi is live, gets traffic, and is the
smallest consumer to prove the pipeline on. Casamigo is the same shape with more
tentacles.

#### What was found (2026-12-02)

**There are two Wix projects, and the adapter writes to the dead one.**

| Project | Id | Role | Has |
| --- | --- | --- | --- |
| Editor (legacy) | `878460ca…` (`WIX_SITE_ID`) | nothing renders it | `Recipes` — 23 template fields (`title1`, `introduction2`, `link-recipes-title`) |
| **Headless** | `56c47f5c…` (`WIX_CMS_SITE_ID`) | **www.susimacdonald.com renders this** | `Listings` — a typed schema (`priceFrom`, `bedsFrom`, `heroImage`, `published`) |

Verified against the Wix API: `Recipes` exists only in the Editor project,
`Listings` only in the Headless one, and the Headless collection already holds
**212 published listings** (196 on 2026-11-26, 16 on 2026-11-30).

`wix_service.py` writes `WIX_SITE_ID` + `WIX_COLLECTION_ID` (`Recipes`), so the
current adapter publishes into the project the site does not read. The 212 live
listings came from a **manual, unscheduled** migration in the headless site repo
(`scripts/migrate-payload-to-wix.mjs`) reading a per-site Payload
(`susi-payload.weareheadless.workers.dev`), not the catalog.

**The 17 "empty copy" failures are not a code defect.** They are
`HTTP 402 Payment Required`: the text provider (Entrim) is out of credits. The
writer is fine; it has nothing to spend. Verified by calling it directly — 402 on
every attempt, and a working response the moment the same model is called through
OpenRouter.

**The live collection's conventions**, measured across all 212 items:

| Field | Convention |
| --- | --- |
| `currency` | `USD` for sales (199), `MXN` for rentals (13) |
| `saleStatus` | `presale` 155, `resale` 36, `for-rent` 14, `for-sale` 7 |
| `pricePeriod` | `total` 198, `month` 14 |
| `city` | kebab slug (`playa-del-carmen`) |
| `builtArea` | empty on every item — the catalog can fill it |

#### What is built

Three pieces, each small and reversible.

**1. The writer no longer depends on the legacy tree.**
`mcp/mcp_server/wix_writer.py` owns `FIELD_MAPPING` and `GeminiRewriter`, copied
verbatim from `reaiupdate/webflow/wix_update.py`. `wix_content` imports it instead
of loading a file out of `REAI_ROOT` by path. Verified: importing the whole Wix
path loads **zero** `reaiupdate` modules. A test freezes the mapping (a changed
mapping renames live CMS fields) and asserts the boundary.

**2. A catalog-driven trigger exists.**
`mcp/scripts/sync_wix_catalog.py` enqueues durable `sync_wix_listing` jobs from
the catalog. It could previously be enqueued only *after a Webflow publication*,
which last ran 2026-09-07 — the sync was starved, not retired. Eligibility reuses
`wix_service.sync_blockers`, so the script cannot disagree with the job.
Measured: **386 of 730** active developments are eligible; the rest lack current
data or a verified Drive mapping.

**3. The Headless target lives in the one adapter.**
`wix_service.py` writes the typed `Listings` collection when a Headless project is
configured (`WIX_LISTINGS_SITE_ID` / `WIX_LISTINGS_COLLECTION`), and the legacy
`Recipes` map stays beside it as `build_fields` for its existing tests. A second
module was written first and deleted: it duplicated `_fresh_media_url`,
`_import_wix_media`, `_wait_for_wix_media`, the media cache and the gallery split,
against `ADAPTERS.md` §3.3 ("no network, no database"). Net −414 lines.

What the port changed, each from a measured near-miss:

- **Items match on slug** (`ADAPTERS.md` §1.4). The Editor path matched a display
  title plus location, which cannot work on this schema.
- **Image fields are media objects, not URLs.** The site's reader says so: a
  gallery of bare strings made every entry resolve to nothing.
- **`"resale" in resolved_type` is true for `"presale"`**, so every presale was
  labelled a resale. Compared exactly.
- **The rental price is a dict, not a string.**

Verified on `jade` through `wix_service`: succeeded, 23 fields, 9 images; the live
page shows 13 images, $168,644 and the generated sections.

#### What the port has to prove before a batch (measured 2026-12-02)

The field map is correct. A **batch over the whole catalogue is not yet safe**, and
this is the reason the MVP order below is validate-then-write rather than write.

Measured against the 214 live items, matching each to its catalog development:

| Symptom | Count | Cause | Consequence |
| --- | --- | --- | --- |
| catalogue says `create` for a name already live | **9** | slug is `name---city`; the live city differs (`akasha---playa-del-carmen` vs `akasha---tulum`) | a second page for one development, the old one orphaned |
| `saleStatus` would change | **13** | derived from a label the catalog does not reliably have | 8 resales published as presales |
| `city` would become empty | **28** | `zone` promoted over `location` | the site's city pages lose the listing |
| `priceFrom` would move | **128**, several by −5 % | MXN→USD recomputed at today's rate | a live price changes for no source reason |

**None of these is a mapping bug; all four are the same missing input.** The
adapter is handed a catalog row and asked to produce identity and class, and the
catalog does not hold them: `developments` has `location`, not the live city slug;
no field for presale/resale; and the price is a source-stated MXN range that the
adapter converts on every run.

So the rule this section already stated for classification applies to all four:
**an existing item keeps its own value.** Concretely, for an update the adapter must
not write `slug`, `city`, `saleStatus`, or `currency` — it reads them from the
remote item and writes only facts whose source actually moved. "What the catalog
knows" and "what the site already decided" are different things, and a sync may
only reconcile the first.

Two of those four then need a home, not a workaround:

- **Identity** — the live slug is the URL. `slug` becomes write-once (create, then
  immutable) and the catalog stops deriving it from `location` on every run.
  A development whose live city differs from its catalog city is a **data defect
  in the catalog**, fixed once, not a sync behaviour.
- **Classification** — presale/resale is an owner-stated fact (`ADAPTERS.md` §1:
  "if a value is wrong, fix it where the fact is derived"). It belongs in the
  catalog, so both consumers and the site read one answer. Until it is there, the
  adapter copies it from the live item.

**Exchange rate is not a sync trigger.** The price is stated in MXN by the
developer; `priceFrom` is a USD conversion. Writing a new USD figure whenever the
rate moves makes the site's price drift with the currency instead of the sheet.
The published number is frozen until the source range changes — the rate is part
of the receipt, not part of every run.

#### What remains for the MVP

The order is **isolate → validate → write**, and the middle step is not a formality:
§5.6's measured defects are what a batch would publish if the adapter wrote
everything it can compute.

**Implemented 2026-12-03.** The isolation and validation steps are done, and two
measurements changed what they do:

| Step | What was built | Effect |
| --- | --- | --- |
| Isolate (U5) | `catalog.require_published`; the sync refuses an unpublished development before reading; classification moved to `normalize` | a publish can no longer extract; 174 eligible were extracting on read |
| Validate (U6) | `scripts/validate_wix_sync.py` | reproduces every defect below, read-only |
| Write-once (U6) | `wix_links.pinned_*`; `_pinned_identity`, `_pinned_copy`, `_pinned_classification` | a re-sync of a live item changes no URL, category, city or prose |
| Freeze price (U6) | `pinned_price_source` | 77 live prices kept instead of rewritten by the rate |
| Duplicates (U6) | `scripts/link_wix_duplicates.py`, `scripts/pin_wix_identity.py` | 9 duplicate pages → 0; 136 links adopted |
| Publish facts (U1) | `scripts/publish_mcp_facts.py` | 14 published; 496 are genuinely missing content |

Two things the implementation proved that the measurement could not:

- **The 174 were not a publish step that never ran.** 160 of them are missing a
  price, images or a description. Only 14 had facts to publish. So the isolation is
  safe and the rest is a content problem, which is now named per development
  instead of appearing as a silent extraction.
- **The catalogue uses a different property-type vocabulary than the collection.**
  It says "Casas", "Town", "Apartment"; the live collection uses `condo`,
  `townhouse`, `house`. Aliasing across them moved 66 items between filter pages,
  so `propertyTypes` is now read from the live item too.

| # | Work | State | Acceptance |
| --- | --- | --- | --- |
| W1 | Unblock prose: top up Entrim, or point `TEXT_*` at OpenRouter | **blocked (spend)** | copy generates without a 402 |
| W2 | Media: `heroImage`/`gallery` import, media objects | **done** | jade live with 13 images |
| W3 | Isolate the read path (§5.7) | **done** | the sync refuses an unpublished development; `_build_structured` is not called |
| W4 | Read-only validation report | **done** | `validate_wix_sync.py` reproduces the §5.6 table |
| W5 | Write-once identity, classification, copy, price | **done** | a dry run of a live item writes no identity or prose |
| W6 | One `--apply` on a live listing, then the page | **done** | `akasha` re-synced: URL, $184,000, copy and 14 images preserved |
| W7 | Batch the genuinely new only | todo | 294 creates, after the 9 duplicates are resolved |
| W8 | Retire the Editor path and `migrate-payload-to-wix.mjs` | todo | one adapter per consumer |

W1 is a decision (spend), not engineering. W7 is the first step that writes at
scale, and it is only safe now because W5 exists.


### 5.7 Isolating extraction from publication

`catalog.build_payload(dev)` returns the last approved `mcp` publication when one
exists, and otherwise **runs extraction on the read**. That fallback is why the MCP
server carries `extract_info` (1,675 lines) and `extractor` (538), and why the
publish path does too.

Measured on what it means for Susi: of the 386 eligible developments, **212 read a
pinned revision and 174 extract live inside the sync**. Those 174 are not a
different class of listing — they are the ones whose `mcp` publication was never
created, and the sync silently paid for an extraction to cover it.

That is the coupling to remove, and it is a boundary rather than a rewrite (§7.3):

| Read | Before | Target |
| --- | --- | --- |
| MCP tools, Wix sync, any consumer | pinned revision **or** live extraction | pinned revision only |
| Unpublished development | extracted on read | `not_published`, and the caller says so |
| Extraction | reachable from every reader | only from the ingestion worker |

The consequence is honest and has to be stated: **174 of the 386 currently eligible
would become "not published"**. That is not a regression the sync should hide — it
is the work W3 does first: publish the facts the catalog already has, so the
number is zero before the fallback is deleted.

For Susi specifically this closes a real hole. The sync currently extracts inside a
`sync_wix_listing` job, so the same development can be extracted twice in one day
with different results, and the copy written to Wix depends on when the job ran
rather than on an approved source.

### 5.8 The Casamigo adapter: same boundary, new target

Casamigo is the next target and it is the same shape (§5.6: "the same thing, just
with more tentacles"). `payload_listing.py` already is the adapter's writer —
`build_product`, `build_facts`, `listing_slug`, `write_listing` — and it is the one
adapter that already passes the isolation test: its import closure is **1 module**,
with no extraction in it.

What it is missing is the contract every other adapter has (`ADAPTERS.md` §3):

| Requirement | Wix | Payload |
| --- | --- | --- |
| Pure field map: payload → dict | `build_listings_fields` | absent; `build_product` reads a live API |
| Upsert by stable identity | slug | `listing_slug` **reads the tenant API** to decide |
| `publication_revisions` row | **also absent** | **absent** |
| Target in `PUBLICATION_TARGETS` | `wix` | **absent** (`mcp`, `webflow`, `wix`) |

So both adapters are missing the same thing, and the fix is one thing done twice:
a `publication_revisions` row with `base_revision`, `content_hash` and
`remote_item_id`. There is no third store and no new table — `payload_listing`
records plain receipts today only because nothing calls it (there is no
`wix_links` equivalent, and no `casamigo` target at all).

Two things must **not** be built here, because the doc already rejects them:

- **not a second content path.** `ops/push_listing_preview.py` bypasses the adapter
  and reads the frozen Webflow export; it is migration-only and is retired, not
  mirrored (§8.5, `ADAPTERS.md` §6).
- **not a Casamigo-local publisher.** The site reads its own D1 copy (§8.5). The
  adapter writes the copy; it does not decide what the site renders.

**The order is deliberately Wix first.** Susi is 386 listings onto one collection
with a working writer; Casamigo is the same adapter plus facts, media, two locales
and an owner-approval gate. Proving the revision contract on Susi means the
Casamigo work starts from a contract that already ran in production, instead of
adding receipts to two adapters at once.

### 5.10 Sale class: read it, do not infer it

This was the last assumption in the pipeline that a rule could not carry, and the
measurement is clean: **the same rule set was wrong in both directions on the same
catalogue.**

| Development | Rule said | Truth | Why the rule failed |
| --- | --- | --- | --- |
| `cardinal-tulum` | Resale | new development, delivering June 2026 | its salesbook says *"On-resale prices based on market demand"* — a market argument |
| `sunrise-residences` | Resale | new development | an investment diagram lists *"Future Resale"* as an exit strategy |
| `maki-tulum-district` | Presale | one owner's resale | the evidence is `VILLA REVENTA.pdf`, filed as doc type `other` |
| `torre-48`, `aak-g01`, `magia-102g` | Resale | completed, developer still selling | the `ready + unit for sale` rule — the delivery-in-the-past inference |

The four cases have nothing in common except that the decision is a reading task.
What separates the classes is **the shape of the evidence**, not a keyword:

- a developer sells many units from one sheet, and shows renders of buildings that
  do not exist yet;
- a completed development sells its remaining stock the same way, but says
  immediate delivery;
- an owner sells one unit, photographs the actual furnished apartment, and has no
  delivery schedule because it already exists.

So the class is read by the model, from the documents, and stored as a fact with
its evidence. The rules stay only as the fallback for a development the reader
cannot read. Precedent: `structure_classifier` and `image_caption` already use the
model to decide a classification, with the deterministic path as fallback.

**Three classes, not two.** The pipeline had presale and resale, and collapsed
everything else into presale. That loses the distinction a buyer of a finished unit
cares about. The live site already renders a third state:

| Class | Means | The site's value |
| --- | --- | --- |
| `presale` | not finished, or sold before completion | `presale` |
| `completed` | finished, developer selling its own unsold units as new | `for-sale` |
| `resale` | one owner's existing unit | `resale` |
| `rental` | monthly | `for-rent` |

**The honest part: verification.** Every verdict must quote the source, and a quote
that is not in the text rejects the verdict — an invented sale class changes the
copy, the analysis and the page, so no answer is better than a guessed one. Measured
the day it was built: given an empty `DOCUMENTS` section the reader produced a
confident `presale` with three fabricated quotes. The call is now refused before it
is made when a development has no readable document, and the quote check catches
the rest.

**An operator's `Resale` outranks the reader.** When the CRM and the reader
disagreed (6 of 24 cases with a stated status), every single one was a case of both
being true: a completed development whose remaining stock is being resold by
owners (`areia-tulum`, `club-aqua`, `torre-48`). The reader describes *the
building*; the CRM describes *the unit on offer*. So the CRM wins and the reading
is kept as evidence of what the building is. That is also the useful discovery:
the catalogue is development-level, so a true single-unit resale is rare — measured
one in the first 36 and two in the first 23 under the improved prompt — and most
"resales" in the CRM are completed developments selling resold stock.

**The single strongest signal is how many units are for sale**, and the prompt says
so. `aak-g01` was first read as `completed` because the unit is furnished and
turnkey; the document actually says *"Total Units in Project: 30, Unit For Sale:
G1"* — one named unit with its own price and HOA, which is a resale. `torre-48`
carries documents literally titled *"Torre 48 Reventa 401"* and *"...403"*, with a
price and HOA for each: resale. A sheet pricing many units is the developer selling
stock.

Measured across the catalogue (2026-12-03): of 730 active developments, **472 have
readable documents** and the other 258 do not, so those keep the deterministic
class. The batch read 435 and returned `no verdict` for the rest, rather than
guessing; every stored verdict carries a quote that was verified against the text.
A development with no documents is refused before the model is called at all.

The distribution is itself a finding: **presale 301, completed 123, resale 11**.

Why this matters beyond the label — the three classes change the analysis:

- a **presale** carries construction and delivery risk, so the memo discusses
  delivery, the developer and the payment schedule;
- a **completed but unsold** unit has neither, and its honest case is what exists
  today versus what the money buys elsewhere — that is the case the old pipeline
  could not express at all;
- a **resale** inverts the evidence: no developer, one owner, and the comparables
  are other resales rather than the developer's sheet.

That is the different research modules concatenating into one listing: the class
decides which modules are even relevant.

### 5.9 Automating the last human step

The pipeline's remaining manual step is the map point, and it is manual for a
measured reason: an automatic geocoder cannot tell a development from a
neighbouring one with the same name, and a wrong pin is worse than no pin.
`mcp/scripts/backfill_gmaps.py`'s own docstring says the pipeline "deliberately
does NOT auto-geocode".

**Implemented 2026-12-03**, and the measurement held: the two problems are
different sizes and only one needs a human.

| Work | Result |
| --- | --- |
| A1 `backfill_addresses.py` | **281 → 0.** Every trusted pin now has its formatted address. No judgement was needed, as expected. |
| A2 a pin is optional | `location_required` became the warning `location_optional`; publishable developments went 14 → 56 |
| A3 `resolve_locations.py` | 222 attempted: **14 resolved, 205 proposed with evidence, 3 escalated** |

The resolver's honest distribution is the point. It proposed 205 rather than
resolving them, because a candidate that does not name the development is a
suggestion, not a fact. Each proposal is a `catalog_review_cases` row carrying the
candidate and the quote, so the owner confirms in one click instead of researching
from scratch. Fourteen resolved because a quoted street was corroborated by the
lookup — two sources agreeing on a street is a fact.

One rule worth recording, because it is what separates this from the geocoder that
failed: **resolution requires corroboration.** A source coordinate, or a street the
lookup echoes back, resolves. Everything else proposes. A `beds`-style alias guess
would have resolved more and been wrong, which is exactly the failure that made
this manual.

Measured on the 730 active developments (before the work):

| State | Count |
| --- | --- |
| has coordinates | 474 |
| **has coordinates, no formatted address** | **281** |
| **no coordinates** | **256** |
| …of those, city *and* zone known | 222 |
| …of those, with an address-like string in a document | 85 |

Two different problems hide in that table, and only one of them needs a human:

**1. The 281 with a pin and no address are not blocked at all.** They already pass
`_has_confirmed_location` (`operations_service.py:205`), and Wix writes their
`latitude`/`longitude`. What is missing is the *formatted address*, which is a
reverse-geocode of a point that is already trusted. That is a lookup with one
correct answer — no judgement, no false positives — and it is currently counted as
"location incomplete" only because no step ever filled it.

**2. The 256 with no pin are the real review.** The address is not usually in the
document as text; it is in the brochure as a map, a site plan, or a landmark
("sobre la 5a Avenida", "manzana 23"). A geocoder guesses and is wrong in exactly
the way that made this manual. This is where an agent belongs, and the reason it
can now work is that it has what the geocoder does not: the development's own
documents, its city and zone, its neighbours' confirmed coordinates, and the ability
to say "I cannot tell".

So the design is three outcomes, not two:

| Outcome | Condition | Action |
| --- | --- | --- |
| **resolve** | a pin is already confirmed, or the address resolves unambiguously | write it, with the evidence quoted |
| **propose** | a candidate exists and is plausible but not provable | leave a review case with the candidate and the quote; the owner confirms in one click |
| **escalate** | nothing in the sources locates it | stays a review case, and the listing publishes without a map |

The rule that keeps this honest is the one already in the catalog: a resolved
coordinate carries its **evidence** (`gmaps_formatted_address`, the source
document and the quote), exactly as `extract_info` does for other facts. A value
without evidence is not a resolution, it is a guess — which is what "too many false
positives" meant.

That also fixes the thing that makes the current gate feel arbitrary: a listing
**does not need a pin to publish**, and today it does (`location_required` blocks
`validate_mcp_payload`). A pin is one optional fact with a designed empty state
(no map), not a precondition. Blocking publication on it is why the last mile
needed a human for every listing rather than for the ones that were genuinely
ambiguous.

This is **not** new machinery. It is `catalog_review_cases` (already the review
store), `operations_service.save_location` (already the write with provenance),
`mcp/web/admin.py`'s existing Google search and map-URL parsing (already the
lookup), and the extraction's existing evidence pattern. The work is an agent step
that uses them and records which of the three outcomes it reached.



## 6. Legibility: why nobody can tell what is live

This section exists because the author of this document — with the entire
filesystem, the database and the running processes available — diagnosed the
system **wrongly twice in one afternoon**. That is not a personal failure. It is
the most reliable test of legibility there is: if a careful reader with full
access gets it wrong, nobody can get it right.

### 6.1 The measurements

**One tree, five names on disk.**

| Path | What it is |
| --- | --- |
| `/srv/content-platform` | the real directory |
| `/REAIupdate` | symlink → `content-platform/reaiupdate` |
| `/MCP` | symlink → `content-platform/mcp` |
| `/REAIupdate.pre-migration` | a second full copy, 2.4 GB, referenced by nothing |
| `/MCP.pre-migration` | a third copy, 18 MB, referenced by nothing |

Plus `/REAI`, an empty directory owned by a user named `REAI`, referenced only by
an archived systemd unit. Three of these five names appear in no running
configuration; nothing on the host tells you which of them matters.

**The declared architecture is the opposite of the actual work.**

`docs/ARCHITECTURE.md` (2026-12-01) already says the right thing: the MCP catalog
owns the facts, tenant sites are projections, and `reaiupdate/` is *"legacy
research pipeline; not the source of truth"*.

Since that document was written:

| Area | Commits |
| --- | --- |
| `reaiupdate/` — declared legacy | **14** |
| `mcp/` — declared the owner | 5 |
| `ops/` | 3 |

The legacy tree is receiving **three times the development** of the system that
is supposed to own the facts. The architecture is documented and then not
followed, and nothing detects the divergence because nothing measures it.

**Dead systems are still on disk, and still look alive.**

| Thing | State | Still present |
| --- | --- | --- |
| Qdrant | not running, no data | 12 files import it; `price_updater` needs it |
| `price_updater` | dead, replaced | 3,695 lines, an orchestrator entry, a test |
| `price_observations` | dead, replaced | a table, a backfill script, two readers |
| Webflow publishing | last job **2026-09-07** | 11 `webflow/` files, 780 link rows, 14 recent commits |
| `reaiupdate` | declared legacy | 14 commits since the doc, 6.0 GB with its venv |
| `.pre-migration` copies | referenced by nothing | **2.4 GB** |
| `/mnt/storage` asset origin | 6 nginx roots, live and load-bearing | **91 GB** — not dead weight (see §5.3) |

**A retirement was documented in a place nobody reads.** `price_updater` was
disabled on **2026-10-06**, and the explanation exists as exactly one line — a
comment in the host crontab:

```
# DISABLED 2026-10-06 - superseded by MCP mcp_scanner hourly price-list detection
# (see casamigo repo docs/OPERATIONS.md). Rollback: re-enable the next line.
# 0 4 * * * /REAIupdate/bin/launch_price_monitor.sh
```

That comment is the only record. It is not in `README.md`, not in
`docs/ARCHITECTURE.md`, not in `reaiupdate/CHANGELOG.md`, and the
`docs/OPERATIONS.md` it points to **does not exist**. So the code looks live, the
table looks live, a test still imports it, and an orchestrator still lists it —
and the only thing saying otherwise is a shell comment on one host, which is also
the same date `price_observations` stops. That is the whole problem in one
example: **the retirement happened, and the filesystem never heard about it.**

**One concept, many homes.** The catalogue exists as `mcp_catalog.db` (395 MB,
live), a Webflow export (7.0 GB, frozen 3 November), and the tenant's own Payload
D1. Price facts exist as `price_sqm` (live), `price_observations` (dead), and
`price-per-sqm-by-typology` in product attributes (live-ish). Media exists in R2
per tenant, in `/mnt/storage/reai_assets`, and in `/mnt/storage/mcp_storage`.

### 6.2 Why this is an architecture problem, not tidiness

Every one of the failures in §1.3 and §5 came from this, not from code quality:

- I read `price_observations` as the live price path **because it was next to
  `price_sqm` and nothing said which was current.** It is dead.
- I read `price_updater` as "unscheduled" **because it is still in the tree,
  still imported by a test, still listed in an orchestrator.** It is dead.
- The owner had to explain both. That is the cost.

A newcomer, or an agent, or a future maintainer pays the same cost every time.
**This is the mechanism that produces "any update is too complicated":** before
changing anything you must first work out which of five copies and three tables
is real.

### 6.3 The rule

> **A thing is either live and reachable from a documented entry point, or it is
> deleted. There is no third state called "still in the tree".**

This is the same rule as `AGENTS.md`'s "no parallel architecture or silent
recovery path", applied to the repository itself rather than to the runtime.

Corollaries:

- **Nothing dead stays.** Deleting is not risky when the code is in Git; keeping
  it is risky, because it is indistinguishable from live code.
- **One name per thing.** No symlink alias, no `.pre-migration` copy, no
  `-legacy` directory. If two names exist, one of them is a lie.
- **The declared architecture is enforced, not documented.** If
  `ARCHITECTURE.md` says `reaiupdate` is legacy, either it stops receiving
  commits or the document is wrong. A doc that nothing checks is decoration.
- **One concept, one home.** The catalogue is in one database. Prices are in one
  table. Media is in one store. If a second copy is needed it is a projection
  with a name that says so.

### 6.4 The legibility test

This is the test that would have caught all of the above, and it is the reason
this section is in the document rather than in a cleanup ticket:

> **Give a competent engineer the host and one hour, with no access to this
> document. Ask them to answer: what produces a listing page? which database is
> the record? which of these directories is live?**
>
> If they cannot answer with confidence, the system is not maintainable,
> regardless of how clean its code is.

A second test, cheaper and runnable today:

```sh
# Every path that appears in a running configuration, and whether it resolves.
pm2 jlist | jq -r '.[].pm2_env.pm_cwd' | sort -u
crontab -l | grep -oE '/[A-Za-z0-9_.-]+' | sort -u
# Every top-level directory on the host, and whether anything references it.
for d in /*/; do printf '%-32s %s
' "$d" \
  "$(grep -rl "$d" /etc /home/admin/.pm2 2>/dev/null | wc -l)"; done
```

Anything that appears on disk and nowhere in the first two lists is dead weight
pretending to be part of the system.

### 6.5 What this changes about the plan

It adds a track, and promotes part of it to first:

**Track L — legibility.** Small, mechanical, and it is the one that stops the
next person (or agent) repeating this afternoon.

| # | Work | Acceptance |
| --- | --- | --- |
| L1 | Delete `/REAIupdate.pre-migration`, `/MCP.pre-migration`, `/REAI` | neither path exists; nothing breaks |
| L2 | Delete `price_updater`, its orchestrator entry and test; drop `price_observations` and its backfill | `grep -r price_updater` returns only Git history |
| L3 | Delete Qdrant code paths (`lib/qdrant_utils.py`, index scripts, payload updates) | no imports of `qdrant_client` remain in live code |
| L4 | Decide Webflow: delete `reaiupdate/webflow/` (last publish 2026-09-07) or name it as live | the directory is gone, or listed in `ARCHITECTURE.md` as current |
| L5 | Put `reaiupdate/` on a deletion path: inventory what MCP does not replace, then delete | `reaiupdate/` is gone or reduced to a named, documented remainder |
| L6 | Document `/mnt/storage` as the public asset origin, with its six nginx aliases and each tree's writer | named in `ARCHITECTURE.md`; never mistaken for scratch (§5.3) |
| L7 | Replace the symlinks with the real path, or make the real path the only name | one name per tree, in `pm2` and cron |
| L8 | Add the legibility test (§6.4) to onboarding, and run it after L1–L7 | a reader unprompted can answer the three questions |

L1–L3 are hours. L4–L5 are days. L6 is documentation and prevents a deletion
mistake — `/mnt/storage` looks like scratch and is the website's asset origin.
None of them requires a rewrite, and each removes something that currently makes
the system harder to reason about.

---

## 7. The target system: four named things, and `reaiupdate` dies

This is the structural decision the rest of the document was circling. It is
stated once here, plainly, because every previous version described layers without
naming the systems that own them.

### 7.1 The four things

```
                        ┌─ the asset origin ────────────────────────────┐
                        │ static.casamigo.net  (nginx, 6 alias roots)   │
                        │ /mnt/storage: images, floor plans, documents, │
                        │ videos, assets — 91 GB, live, immutable cache │
                        └───────────────────────────────────────────────┘
                              ▲                       │
             ingestion writes │                       │ the site reads
             MediaMarkdown,   │                       │ them back at the
             WebP, documents  │                       │ same public paths
                              │                       ▼
┌──────────────────────────────────────┐   ┌──────────────────────────────┐
│ 1. INGESTION  (worker)               │   │ 4. PUBLICATION               │
│    scan developer Drive folders      │   │    catalog → each consumer   │
│    extract · classify · price_sqm    │   │    payload  → casamigo.net   │
└──────────────────────────────────────┘   │    wix      → susimacdonald  │
                  │                        │             (listings,      │
                  │                        │              guides, blog)  │
                  │                        └──────────────────────────────┘
                  │ facts                                  ▲
                  ▼                                        │
┌──────────────────────────────────────┐                   │
│ 2. THE CATALOG  (the record)         │───────────────────┘
│    mcp_catalog.db · 394 MB · 46 tbls │
└──────────────────────────────────────┘
        ▲                    │
        │ research docs      │ read-only
┌───────┴────────┐   ┌───────▼──────────────────────────────────────┐
│ 5. RESEARCH    │   │ 3. MCP SERVER   just an MCP                  │
│ city briefs,   │   │    7 tools over the catalog                  │
│ developer      │   │    no scanning, no extraction, no writes     │
│ profiles       │   └──────────────────────────────────────────────┘
└────────────────┘
```

**Casamigo is both ends of this loop, and that is not a mistake.** The scanner
originates from Casamigo's own CMS export and developer Drive — Casamigo is where
the legacy pipeline started, so it is a *source*. The published site and its asset
origin are also where the facts end up, so it is a *consumer*. One tenant can be
both without being a second pipeline, as long as the catalog sits between the two
directions and neither end reads the other directly.

What follows from that: the asset origin is written by ingestion and read by the
site, so it is neither pure source nor pure consumer — it is the boundary where
the two meet. That is why `/mnt/storage` looked like storage and is not.

Five boxes, but only **four systems** — research writes into the catalog, so it is
a producer, not a store. The rule that makes this workable:

> **One owner per concern.** Ingestion produces facts. The catalog holds them.
> MCP reads them. Publication projects them. Research produces documents that go
> into the catalog like any other fact. The asset origin is a boundary, not a
> store.

### 7.2 Where each lives today, and where it must live

| Concern | Today | Target |
| --- | --- | --- |
| Ingestion | `mcp/mcp_server/{scanner_service,sync,extract_info,extractor,classifier,price_sqm}.py` — scheduled by `mcp_scanner` | same code, but it is a **worker**, not part of the MCP server |
| Catalog | `mcp/data/mcp_catalog.db` | unchanged; named as the record (§8.5) |
| MCP server | `mcp/mcp_server/server.py`, 7 tools, but imports `catalog` which imports `extract_info` | **only** read modules; no extraction import |
| Publication | `publication_drafts` + `publication_revisions` (targets `mcp`, `webflow`); `payload_listing.py`, `wix_service.py` | one adapter per consumer, one publisher entry point; targets are `mcp`, `casamigo`, `wix` — `webflow` retired (§5.5) |
| Research | split: `city_briefs` table + `reaiupdate/intelligence/` + Wix city guides | one module writing catalog rows |
| Asset origin | nginx `static.casamigo.net`, six aliases into `/mnt/storage` | unchanged — it is a web root, not scratch (§5.3) |
| **Legacy** | `reaiupdate/` — 6.0 GB, 66,599 LOC, 149 files | **deleted** |

### 7.3 The dependency that keeps the MCP server from being an MCP

`server.py` imports `catalog`, and `catalog.build_payload()` **runs extraction**
when no publication exists:

```python
# catalog.py:607
if include_published and lead_id is None:
    published = db.get_latest_publication_revision(dev["slug"], "mcp")
    if published: return payload        # fast path, a read
...
structured = _build_structured(slug, documents)   # 883+ lines of extraction
```

So today: **an MCP request can trigger document extraction.** That is why the MCP
server carries `extract_info` (1,675 lines) and `extractor` (538), and why it
cannot be just an MCP.

The fix is a boundary, not a rewrite:

> **`catalog` assembles from published facts. `ingestion` builds them. If a
> development has no publication, the MCP returns "not published yet" — it does
> not extract on read.**

Measured: **220 of 775 developments have a succeeded `mcp` publication revision**,
so 555 would return "not published". That is honest, and it is also an argument
for making publication automatic (§8.5 S2) rather than for extracting inside a
read.

### 7.4 `reaiupdate` dies. What must survive it.

`reaiupdate` is 66,599 lines across 149 files and 6.0 GB on disk. It is declared
legacy in `docs/ARCHITECTURE.md` and has received **14 commits since that
document was written**, against 5 in `mcp/`. Deleting it is therefore not
cleanup — it is the decision.

Before it can go, four things must be accounted for. Each is either already
replaced or must be, and none requires `reaiupdate` to survive:

| What `reaiupdate` still does | Replaced by | Status |
| --- | --- | --- |
| Per-listing price tables (`price_updater`) | `price_sqm` + the developer's sheet | **done**; disabled 2026-10-06, documented in a crontab comment only |
| Document scanning / extraction | `mcp_scanner` | **done** |
| Caseamigo listing import | `mcp/scripts/create_listing_in_payload.py` + `payload_listing.py` | partly; one manual step (§8.5 S2) |
| The Susi Macdonald weekly article (Wix) | `editorial` (`weareheadless/editorial`) | **not yet** — this is the one genuine dependency |
| City brochures / city guides | `city_briefs` in the catalog | research still writes here |
| The memo (`generate_investment_brief`) | `investment_analysis_cache` in the catalog | partly; the writer still lives in `reaiupdate/intelligence/` |

The honest reading: **`reaiupdate` can die everywhere except the editorial writer
and the memo generator**, and both are movable because they only need a brief and
an LLM client — not the 6 GB tree around them.

### 7.5 The order this implies

1. **Cut the read path.** `catalog` stops importing `extract_info`; an unpublished
   development returns "not published". `mcp/` becomes an MCP. Days.
2. **Make publication automatic.** Every development with facts gets a
   publication revision on a schedule, so "not published" shrinks to zero. (§8.5)
3. **Move the two survivors.** The editorial writer and the memo generator move
   out of `reaiupdate` into a small module that takes a brief and returns text.
4. **Delete `reaiupdate`.** After 1–3 it has no callers. Delete the `.pre-migration`
   copies in the same commit (§6.5).
5. **Then** the quality work: typed facts, synthesis, design (§10, §14).

Steps 1–4 are the answer to "REAIupdate needs to die" and they are **two to three
weeks**, not a rebuild, because three of the four dependencies are already
replaced and the fourth is a writer.

---

---

## 8. The design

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

### 8.1 Research layer (shared, slow)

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

### 8.2 Computation layer (no model)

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

**Open question to resolve before migration** (§17): whether `pulse_metrics`
coverage is sufficient for every listing to get a cohort verdict, or whether some
listings fall back to the "no verdict" state.

### 8.3 Asset facts (per listing, deterministic)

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

### 8.4 Synthesis (per listing, generated, rare)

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

### 8.5 The store: where facts live, and where they are served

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

An earlier draft of §8.5 designed a store from nothing. It does not have to be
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
— and note that five of the six already exist in `mcp_catalog.db` (§8.5).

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
  freshness gate (§11) needs to know when a fact was true.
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

## 9. Why this is cheaper and more maintainable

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

## 10. Extraction: three jobs, not one

This section is written to be executed, not admired. It records the measured state,
the split that must be respected, and the order to work in.

### 10.1 Measured state (2026-12-01)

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

### 10.2 The three jobs that must stay separate

Merging these is how the original pipeline became unmaintainable. They have
different triggers, different failure modes, and different inputs.

**1. Document extraction — deterministic, per listing, re-runnable.**
Read a price sheet or brochure and pull the numbers: price, unit mix, m², HOA,
delivery date, financing plans, closing cost line items. Rule-based where the
source is structured; model-assisted only for reading, never for deciding. Output
is typed values. Re-running it must be safe and idempotent.

*Corrected 2026-12-03 (§5.10).* "Never for deciding" was one rule too absolute.
Two things are decided today and must be: **sale class** (`presale` / `completed` /
`resale`) and document class. Both are readings of how the evidence is shaped, not
lookups, and rules produced wrong answers in both directions on the same catalogue.
The distinction that keeps this honest is not *who decides* but *what supports the
decision*:

- a numeric fact (a price, a surface, a bedroom count) is extracted and checked
  against the text, because a wrong number is silent;
- a **classification** may be decided by the model, must quote the source, and is
  rejected when the quote is not there. It is stored with its evidence and its
  prompt version, so a changed reader is visible;
- a classification with no readable source is refused, never guessed.

What stays forbidden is unchanged: the model does not decide a *price*, invent a
fact, or write prose into a fact table.

**2. Asset classification — per asset, once, independent.**
Is this image a photograph, a render, a showroom, or a construction photo? Written
to `media.sourceKind` at import. It has nothing to do with prices and must be
re-runnable on its own; today `sourceKind` is empty on all 3,223 media records and
classification happens at render instead, which is why `image-kind.ts` exists.

**2b. Media is a pipeline in its own right, not a field.**
A listing is roughly a third images, and the media path has its own store, its own
failures and its own consumers (§8.5). What it must own:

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
That is synthesis (§8.4). The moment extraction owns writing, it starts making
judgement calls and inherits the failure mode of the memo generator. Keep it out of
this pipeline entirely.

### 10.3 The dependency graph (enforce this)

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

### 10.4 Target contract for the five HTML attributes

The point is to delete `RichBlock` and the `!important` overrides, not to move them.
Each becomes typed values; the page renders them.

```
hoa:        { monthly: number, currency: string, sourceQuote: string, asOf: date }
closing:    { items: [{ label, amount, currency }], totalOneTime: number,
              estimatedPercentOfValue: number, recurring: { label, amount, currency },
              notes: string, asOf: date }
financing:  { plans: [{ label, downPercent, terms, notes }] }
intro:      plain prose, no markup
memo:       superseded by synthesis (§8.4) — do not migrate, retire
```

The closing-costs **calculator is not data**. It is one presentational component:
given `items`, a unit selector and a price, it computes the totals. Storing 332
copies of a program in the database is the defect; a single component is the fix.

`closing-costs-html` is the hardest and the highest value: it is the only one with
executable content, and the only one where the page currently injects script.

### 10.5 Migration sequence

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

### 10.6 Traps that already cost time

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

### 10.7 Acceptance for this section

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

## 11. Freshness: the gate

Independent of the module split, and buildable first.

**The rule:** the analysis has exactly as much standing as the evidence under it.

| Evidence age | Behaviour |
| --- | --- |
| Under 90 days | Full analysis, verdict, rating, price as current |
| 90 days – 1 year | Analysis stands, verdict reads as a position *as of* that date; the price is written and marked as last seen on its date |
| Over a year, source still sharing | The price is **still written** as a last-seen figure with its date; the verdict and rating are withdrawn |
| Source unavailable/removed, or no dated sheet | **No price is asserted.** The page states it cannot assess this listing and invites the reader to request an update |

Rationale: a rating is a claim about the present tense and cannot survive a
two-year-old input. A price is different: if we can date it, publishing it as
"last seen on <date>" is more honest and more useful than hiding it. Only a price
we cannot date at all — no sheet, or a source that is gone — is withheld.
Today 171 listings carry a rating on evidence that is missing or over a year old
(74 stale, 97 absent, of which 84 rated), which means roughly four in ten
published listings assert a judgement they cannot support.

This is also commercially useful: those listings become a reason to contact, not a
silent liability.

Implementation: one predicate over `price-list-updated`, applied to the verdict,
the rating and the displayed price together, so they cannot disagree about how
much they know. The notice fields (`notice`/`noticeEs`) carry the wording; the
price fields carry the dated figure. The page needs a defined "no verdict" state.

---

---

## 12. Build and test before migrating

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

## 13. Order of work (read this first after compaction)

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
is 394 MB, 46 tables, live, and covers 408 of 468 Casamigo listings. §8.5 was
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
TRACK L — LEGIBILITY (start now; hours, not days)
L1. COPIES     delete /REAIupdate.pre-migration, /MCP.pre-migration, /REAI  (§6.5)
L2. DEAD CODE  delete price_updater, its test, its orchestrator entry;
               drop price_observations and its backfill                    (§6.5)
L3. QDRANT     delete the Qdrant code paths; nothing is running it          (§6.5)
L4. RECORD IT  move the "DISABLED 2026-10-06" fact out of the crontab and
               into ARCHITECTURE.md, then delete the crontab comment       (§6.1)
L5. WEBFLOW    delete reaiupdate/webflow/ (last publish 2026-09-07)         (§7.4)
L6. ASSETS     document /mnt/storage as the public asset origin, not scratch;
               six nginx roots, written by ingestion, read by the site      (§5.3)

TRACK M — MAKE MCP AN MCP (the structural fix; ~2 weeks)
M1. READ PATH  catalog stops importing extract_info/extractor. An unpublished
               development returns "not published", not a live extraction.  (§7.3)
M2. WORKER     ingestion (scanner, sync, extract, classify) becomes its own
               worker process with its own entry point, not part of the
               MCP server import graph.                                    (§7.2)
M3. PUBLISH    every development with facts gets a publication revision on a
               schedule, so "not published" shrinks to zero. 220/775 today. (§7.3)
M4. TOOLS      the 7 MCP tools remain read-only; assert it in a test.        (§7.1)

TRACK R — RESEARCH (its own system, not per-listing)
R1. CITY BRIEFS  one module writes city_briefs rows; Wix city guides and
                 Casamigo both read them.                               (§8.1)
R2. DEVELOPER    developer profiles as a keyed research document.        (§8.1)
R3. SCHEDULES    research jobs get their own timer and names.           (§8.1)

TRACK D — DELETE reaiupdate (last of the structural work; ~1 week)
D1. SURVIVORS  move the editorial writer (Susi Wix) and the memo generator
               out of reaiupdate into a small module: brief in, text out. (§7.4)
D2. DELETE     remove reaiupdate/ entirely, including its 5.6 GB venv.      (§7.4)
D3. VERIFY     no cron, PM2, path or import references it; the legibility
               test (§6.4) passes with only the four target systems.      (§6.4)

TRACK U — SUSI MVP (first build: live consumer, smallest surface)       (§5.6)
U1. WRITER     done - the Wix writer no longer loads from reaiupdate
U2. TRIGGER    done - catalog-driven sync, 386 of 730 eligible
U3. ADAPTER    done - catalog -> Headless `Listings`, one adapter, media objects
U4. CREDITS    unblock the 402, or point TEXT_* at OpenRouter
U5. ISOLATE    the sync reads a pinned revision; 174 eligible get published
               first, then the extract-on-read fallback is deleted       (§5.7)
U6. VALIDATE   write-once slug/city/saleStatus/currency, frozen price,
               one read-only report over the 386, fix the 9 city defects (§5.6)
U7. APPLY      one live listing, then a batch of the genuinely new        (§5.6)
U8. RETIRE     wix_service's Editor path and migrate-payload-to-wix.mjs

TRACK W — CASAMIGO (the same adapter, proven second)                    (§5.8)
W1. CONTRACT   add `casamigo` to PUBLICATION_TARGETS; both adapters write a
               publication_revisions row with base_revision + remote_item_id
W2. FIELD MAP  payload_listing.build_product/build_facts become a pure
               payload -> dict; listing_slug stops reading the tenant API
W3. PROVE      one Casamigo listing, revision recorded, then the batch
W4. RETIRE     ops/push_listing_preview.py (it reads the frozen Webflow export)

TRACK A — AUTOMATE THE LAST STEP (the map point)                        (§5.9)
A1. ADDRESS    281 developments have a trusted pin and no formatted address:
               reverse-geocode it. No judgement, no human, one answer.   (§5.9)
A2. UNBLOCK    a missing pin stops blocking publication (it is an optional
               fact with an empty state, not a precondition)             (§5.9)
A3. RESOLVE    an agent step over the 256 without a pin: resolve, propose or
               escalate, each with its evidence; review cases for the rest  (§5.9)
A4. MEASURE    report resolved / proposed / escalated per batch; the target is
               that every listing publishes and only ambiguity waits for a human

TRACK R — RESEARCH (its own system, not per-listing)
R1. CITY BRIEFS  one module writes city_briefs rows; Wix city guides and
                 Casamigo both read them.                               (§8.1)
R2. DEVELOPER    developer profiles as a keyed research document.        (§8.1)
R3. SCHEDULES    research jobs get their own timer and names.           (§8.1)

TRACK P — PUBLISH (Casamigo; the customer-visible win, parallel with M and R)
P1. ROUTE      retire public/property/ snapshots; /property/<slug>/ serves the
               React page. Verify against the PUBLIC url, not /preview.   (§5.2)
P2. SHEET      store the stable /doc/price-list route for all 329 listings and
               sign at request time; stop storing exp=/md5= in a content field. (§5.3)
P3. GATE       freshness rule live: 171 listings lose an unsupportable claim. (§11)
P4. WIX SYNC   re-trigger susimacdonald's listing sync from a catalog publication,
               not from a Webflow revision. ~170 listings missing; 17 recent
               failures because the adapter is handed an empty body.         (§5.5)

TRACK S — CATALOG AND CONTRACT (after M)
S1. RECORD     mcp_catalog.db is named as the record: schema, keys, as_of,
               provenance. Not a new database.                           (§8.5)
S2. CONTRACT   typed facts; retire the -html attributes; delete RichBlock.
               E0→E5.                                                    (§10.5)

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

**What changed from the previous version of this list, and why.**

It used to start with publishing. Publishing is still the customer-visible win,
but it is not the structural one, and the owner named the structural one directly:
*MCP needs to become just an MCP; ingestion and research need their own clear
systems; `reaiupdate` needs to die.* That is now Tracks L → M → R → D, and it is
the shape of the document.

**Track L is hours and comes first** because every other track is currently
priced in uncertainty — "is this the live price table? is this directory used?" L
removes the question. Nothing it deletes is referenced, and Git keeps it.

**Track U is the first build, and it starts from what already works.** Susi is
live, gets traffic, and its pipeline is the smallest: catalog → one collection.
Casamigo is the same shape with more tentacles. Proving U first means the
architecture is validated on a real site before it is applied to the larger one
(§5.6).

**Track M is the real fix** and it is smaller than it sounds: it is a boundary in
one import graph plus a scheduler, not a rewrite. M3 (publish everything) is what
makes M1 safe.

**Track D is the endgame.** Once R owns research and M owns ingestion and the read
path, `reaiupdate` has no callers except two writers, and those move in D1.
Deleting it is then a formality with a 5.6 GB receipt.

**Track P runs in parallel from day one** and is the only one a customer can see.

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

## 14. Implementation plan

The tickets. §13 gives the order and the reasoning; this is the same work
sequenced so each row can be opened, finished and closed, with the acceptance
check that closes it. Every item is independently releasable.

### U — susimacdonald MVP (the first build)

Proves the whole architecture on the smallest live consumer. §5.6 has the
measurements behind each row.

| # | Work | State | Acceptance |
| --- | --- | --- | --- |
| U1.1 | Move the Wix writer out of `reaiupdate` into `mcp_server/wix_writer.py` | **done** | importing the Wix path loads no `reaiupdate` module |
| U1.2 | Freeze `FIELD_MAPPING` and the boundary in a test | **done** | `tests/test_wix_writer_isolation.py` |
| U2.1 | Catalog-driven `sync_wix_catalog.py` (no Webflow dependency) | **done** | 386 of 730 eligible, reported with blockers |
| U3.1 | One adapter: `wix_service.build_listings_fields` → typed `Listings`, matched on slug | **done** | the second module is deleted; 46 adapter tests pass |
| U3.2 | Pin the mapping rules in a test | **done** | `tests/test_wix_listings_fields.py` — 9 tests, `ADAPTERS.md` §3.6 |
| U3.3 | Media: `heroImage`/`gallery` import, media objects | **done** | jade live with 13 images, no duplicates on re-run |
| U4.1 | Unblock prose: top up Entrim, or point `TEXT_*` at OpenRouter | **blocked (spend)** | one listing's copy generates without a 402 |
| **U5.1** | **`catalog.build_payload` stops extracting on read for a sync** (§5.7) | todo | the Wix path imports no `extract_info`/`extractor` |
| **U5.2** | **Publish the 174 eligible that have facts but no `mcp` revision** | todo | eligible-without-revision reaches 0, then the fallback is deleted |
| **U6.1** | **Write-once fields on update: `slug`, `city`, `saleStatus`, `currency`** (§5.6) | todo | re-syncing the 82 matched live items changes none of the four |
| **U6.2** | **Price frozen unless the source range moved; rate recorded in the receipt** | todo | a rate-only change produces no write |
| **U6.3** | **Read-only validation report over the 386, per field, vs the live items** | todo | the four defect counts in §5.6 are reproduced exactly |
| **U6.5** | **Repoint the Spanish field map at `Listings`** (`wix_translation.translation_fields`) | todo | a Spanish write populates the typed schema, not Editor keys |
| U7.1 | `--apply` on one live listing, then verify the page | todo | the public page shows the new values |
| U7.2 | `--apply` on `jade`, then verify the new route | **done** | live at `/real-estate-listings/jade---tulum`, 13 images |
| U7.3 | Batch the genuinely-new only, in groups of 20 | todo | 295 published, no orphaned or duplicate items |
| U8.1 | Retire `wix_service`'s Editor path and `migrate-payload-to-wix.mjs` | todo | one adapter per consumer |

U1–U3 are done and reversible. U4 is a decision, not a task. **U5 and U6 are the
"isolate and validate" step**: they build nothing, they move a read off the publish
path and stop the adapter writing values it did not receive.

### L — legibility (hours; do this first)

| # | Work | Acceptance |
| --- | --- | --- |
| L1.1 | Delete `/REAIupdate.pre-migration`, `/MCP.pre-migration`, `/REAI` | paths gone; `pm2 list` and `crontab -l` unchanged and healthy |
| L2.1 | Delete `pipeline/price_updater.py`, `orchestrators/orchestrator.py`'s entry, `tests/test_delta_perc_regressions.py` | `grep -rn price_updater` returns only `.git` |
| L2.2 | Drop `price_observations`, `backfill_price_observations.py`, `market_data.py`'s use of it | one price table remains: `price_sqm` |
| L3.1 | Delete `lib/qdrant_utils.py`, `scripts/create_qdrant_index.py`, `verify_qdrant_payload.py`, and the payload updates | no live import of `qdrant_client` |
| L4.1 | Move the `DISABLED 2026-10-06` reason into `docs/ARCHITECTURE.md` as a retired-systems table, then delete the crontab comment | a reader finds the retirement without reading a crontab |
| L5.1 | Confirm webflow is retired (last publish 2026-09-07), then delete `reaiupdate/webflow/` | 18,416 lines gone; nothing imports it |
| L6.1 | Document the six `/mnt/storage` trees as the public asset origin, with their nginx alias and their writer | `ARCHITECTURE.md` names the asset origin; nothing on disk is mistaken for scratch |

### M — make MCP an MCP (~2 weeks)

| # | Work | Acceptance |
| --- | --- | --- |
| M1.1 | `catalog.build_payload` returns "not published" instead of calling `_build_structured` | `mcp_server` imports neither `extract_info` nor `extractor` |
| M1.2 | Add a test asserting the MCP import graph contains no extraction module | the closure of `server.py` is ≤ 8 modules |
| M2.1 | Move `scanner_service`, `sync`, `extract_info`, `extractor`, `classifier` to a worker entry point with its own process | `mcp_scanner` runs the worker; `server.py` does not import it |
| M2.2 | The MCP server starts with no catalog writes available | a read-only assertion or a separate DB role |
| M3.1 | Publish on a schedule: every development with facts gets a publication revision | "not published" count trends to 0 from 555/775 |
| M3.2 | Publishing is idempotent and receipted | re-running produces no new revision |

### R — research (its own system)

| # | Work | Acceptance |
| --- | --- | --- |
| R1.1 | One city-brief writer produces `city_briefs` rows; Wix guides and Casamigo both read them | one source, one `as_of`, no second copy |
| R2.1 | Developer profiles as a keyed research document | one description per developer, reused across its listings |
| R3.1 | Research jobs have their own timer and names, separate from ingestion | the schedule lists research by name |

### D — delete `reaiupdate` (~1 week)

| # | Work | Acceptance |
| --- | --- | --- |
| D1.1 | Move the Susi Wix editorial writer into a small module: brief in, article out | it runs without `reaiupdate` on `sys.path` |
| D1.2 | Move `generate_investment_brief` (the memo) the same way | one listing's memo produced without `reaiupdate` |
| D2.1 | Delete `reaiupdate/` including the 5.6 GB venv | 66,599 LOC and 6.0 GB gone |
| D3.1 | Run the legibility test (§6.4) with a reader who has not seen this document | they can name the four systems and the record |

### P — publish (the customer-visible win, 1.5–2 weeks)

| # | Work | Acceptance |
| --- | --- | --- |
| P1.1 | Point `/property/<slug>/` at the React page for one real listing on the public origin | `curl https://www.casamigo.net/property/<slug>/` returns `lu-chapter` markup, both locales |
| P1.2 | Verify that listing at 1440 and 390: no console errors, no hydration mismatch, no overflow, price panel present | screenshots + console clean |
| P1.3 | Delete `public/property/` and `public/es/property/` in one commit | repo drops ~190 MB; `git revert` restores |
| P1.4 | Verify 10 listings across 3 cities on the public origin, both locales | no 404, no empty page |
| P1.5 | Remove or keep `/preview/listing/`; either way it stops being the only surface | one route, not two |
| P2.1 | Leave the `/doc/price-list` route alone — it is correct. Fix the lookup behind it | `freshest_document` resolves for every dev that has a file |
| P2.2 | Re-classify the 49 price sheets filed as `other` (naming variance) | 49 → 0; 421 developments have a `price_list` |
| P2.3 | Only write `price-list-url` when a `price_list` document exists | 0 stored URLs point at nothing (277 today) |
| P2.4 | Resolve CMS slug → development slug once, at write time | the URL cannot drift when a CMS slug changes |
| P2.5 | Three honest sheet states: available, never published, classification failed | no state renders a dead link |
| P3.1 | Freshness predicate over `price-list-updated` | 171 listings show "cannot assess", 96 fresh unchanged |
| P3.2 | "No verdict" component + a route to request a current price | the state renders honestly and offers a next step |
| P4.1 | Trigger `sync_wix_listing` from a catalog publication, not a Webflow revision | a refresh runs with Webflow fully retired |
| P4.2 | Find why the Wix writer is handed an empty body | 17 failures → 0; a refresh returns non-empty copy |
| P4.3 | Reconcile susimacdonald's 195 listings against the 365 published | the difference is explained (paused, rental, no image) not silently missing |
| P4.4 | Confirm prices actually move: change one, observe the Wix listing update | a price change reaches susimacdonald without a manual run |

**P ships a better page to every visitor without touching the legacy pipeline.**
This is the answer to "frozen by complexity": one track that is nothing but value.

Note P2: **the price-sheet link is already correct** (`landing.py` resolves and
signs per request, by design). The work is classification and write discipline,
not a rewrite of the link. That is a smaller job than it looked, and it is the
kind of thing this document got wrong by measuring the URL instead of the lookup.

### S — store and schedule (the real modernisation, ~4 weeks)

| # | Work | Acceptance |
| --- | --- | --- |
| S1.1 | Name `mcp_catalog.db` as the record in the repo map; document its tables, keys, `as_of` | §2 and §8.5 point at it; no second store |
| S1.2 | Fix identity: `aak-g01-tulum` → `aak-g01`. Persist the mapping, stop suffix-stripping at runtime | 468 of 468 listings resolve to a `developments` row |
| S2.1 | One publisher: store → tenant D1, idempotent, keyed `(tenant, record, version)` | re-running produces no change |
| S2.2 | Publish receipts, written to the store | "what is Casamigo serving and from which facts" is answerable |
| S2.3 | Retire the `ops/` readers of the frozen Webflow export | 0 `ops/` scripts read `/mnt/storage/casamigo-export` |
| S3.1 | Delete `pipeline/price_updater.py` and its `orchestrator.py` entry | 3,695 lines gone; no Qdrant requirement remains. Only `tests/test_delta_perc_regressions.py` imports it — that test goes with it |
| S3.2 | Drop `price_observations` and its backfill script; `price_sqm` is the price record | one price table; `price_sqm` written by the scanner |
| S4.1–S4.6 | Typed facts, E0→E5 (§10.5) | no `<script>` or `style=` in any attribute; `RichBlock` deleted |

**S is where "clean pipeline writing to a DB that feeds Casamigo, other sites and
MCP" becomes true** — and most of it is wiring an existing store to an existing
publisher, not building either.

### W — Casamigo adapter (second consumer, same contract)

Proves that the revision contract generalises instead of being a Wix special case.
§5.8 has the measured state of `payload_listing.py`.

| # | Work | State | Acceptance |
| --- | --- | --- | --- |
| W1.1 | `casamigo` in `PUBLICATION_TARGETS`; `db.record_publication` | **done** | a succeeded publish is explainable from the store alone |
| W1.2 | Both adapters write a revision with `content_hash` and `remote_item_id` | **done** | Wix receipts are live (id 1128); Casamigo writes one per publish |
| W2.1 | `build_product`/`build_facts` are a pure payload → dict | **done** | 11 tests; no I/O in the field map |
| W2.2 | `listing_slug` is pure without a bearer | **done** | deterministic for a given payload; the probe is publish-time only |
| W3.1 | One Casamigo listing end to end, revision recorded | todo | the product exists and its fact count matches the payload |
| W3.2 | `ops/push_listing_preview.py` retired | todo | 0 readers of the frozen Webflow export on the publish path |

The Casamigo path now also reads approved facts only
(`scripts/create_listing_in_payload.py`), and names the command that fixes a
missing publication instead of extracting.

### A — automate the last human step

§5.9 has the measurement. The point is *not* to remove the human; it is to stop
asking the human about listings where the answer is already known.

| # | Work | State | Acceptance |
| --- | --- | --- | --- |
| A1.1 | Reverse-geocode the 281 trusted pins lacking a formatted address | **done** | 281 → 0 |
| A2.1 | A missing pin stops being a publication blocker | **done** | `location_optional`; publishable 14 → 56 |
| A3.1 | An agent step over the 256 without a pin: resolve / propose / escalate | **done** — 14 / 205 / 3 |
| A3.2 | A resolved coordinate carries its source document and quote | **done** — `evidence()` returns the document and the quote |
| A4.1 | Report the three outcomes per batch | **done** — `resolve_locations.py` prints all three |

A1 is arithmetic and shipped alone. A2 removed the artificial block on 256 listings.
A3 is the only part that is judgement, and it stayed bounded: 205 of 222 were
proposed rather than resolved, because a candidate that does not name the
development is a suggestion. The 205 review cases are the owner's queue, each with
its candidate already attached.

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

In this order, and the first two are the same day:

1. **L1 + L2 + L3 — delete the copies, the dead price engine and Qdrant.** Hours.
   `/REAIupdate.pre-migration` (2.4 GB), `/MCP.pre-migration`, `/REAI`,
   `price_updater` (3,695 lines), `price_observations`, and every `qdrant_client`
   import. This is the step that makes the rest of the document readable, and it
   cannot break anything because nothing references what it removes.
2. **L4 — write the retirement down.** Move "DISABLED 2026-10-06, superseded by
   the scanner" out of the crontab into `docs/ARCHITECTURE.md`. A retirement that
   lives in a shell comment is why this document got the diagnosis wrong twice.
3. **P1.1 / P1.2 — verify the React page on one real public URL.** Separate work,
   no dependency on 1–2, and it tells us whether the redesign ships in days.
4. **M1.1 — try the boundary.** Make `catalog.build_payload` return "not
   published" for one development and confirm the page handles it. This is the
   single change that proves MCP can be just an MCP, and it is hours, not weeks.

---

---

## 15. Pages and design are a separate pipeline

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
  it is not (this is what makes the gate of §11 possible).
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

The **assembly** in §8: at render, the page reads the listing's facts, the shared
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

## 16. The restructure, done once

This is the part that answers "make it clean and manageable". It is deliberately
small: renaming, moving, and deleting. No new system.

### 16.1 The target

```
PLATFORM      site-agent          how content becomes a site; the runtime
WRITER        editorial           brief in, article out, adapter to a destination
RESEARCH      content-platform    where evidence comes from (renamed, see below)
TENANT        casamigo-web        one site: design, composition, content
STATE         site-agent-api      runtime data, backed up, never a codebase
```

Each has one job and one reason to change. Content never moves upward into the
platform; design never moves upward into the writer.

### 16.2 The moves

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
`generate_investment_brief.py` is replaced by §8.4 synthesis. Migrating its HTML
(§10.4) would preserve the thing this plan removes.

**F. Delete `price_updater` and its tables.** It is already replaced (§1.3):
`price_sqm` carries price per m² by unit type, and the developer's own sheet is
shared instead of a drawn table. `pipeline/price_updater.py` (3,695 lines), its
entry in `orchestrators/orchestrator.py`'s script list, the Qdrant dependency it
implies, and `price_observations` with its backfill script all go. This is the
cheapest step in the document and the one that most reduces the sense of
complexity, because it is 3,695 lines of the impression that pricing is hard.

### 16.3 What stays separate, and why

**Listings are not articles** (§2.3) — two shapes, two gates — but **both are
projections of the same catalogue**, and susimacdonald already receives both. So
the restructure is not "articles to editorial, listings elsewhere": it is articles
to editorial, listings to the publication track, and both reading one record
(§5.5, §7). They may converge later; when they do, a listing arrives as a brief
shape plus a `payload` adapter, not as a fourth system.

### 16.4 Order, and what must not happen

1. Rename and split directories (14.2 A, B). No behaviour change.
2. Finish the dispatch seam (14.2 C). Articles only; listings untouched.
3. `payload` adapter, proven on one article for a Casamigo route.
4. Document state (14.2 D).
5. Delete `price_updater` and its tables (14.2 F) — independent, and cheap.
6. Then the listing work in §13.

**Must not happen:** moving listing generation into `casamigo-web` (each site
would then carry its own pipeline); adding a second editorial system for Casamigo;
or a bulk repository reorganisation before one article has been published through
a non-Wix adapter.

### 16.5 Acceptance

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

## 17. Scale, effort, and what runs meanwhile

Two questions a plan has to answer and this one did not: how big is the rebuild,
and what serves readers while it happens.

### 17.1 Effort, revised after measuring

The first version of this table priced a rebuild of things that turned out to
already exist (the store, the scanner, the identity map) and did not price the
things that actually cost the team time (the blocked public route, the expired
sheet links, the dead engine still in the tree). Revised:

| Work | Track | Scope | Effort |
| --- | --- | --- | --- |
| Cycle measurement | — | 45 references classified | **done** |
| L1–L6 Legibility | L | delete 3 copies, dead engine, Qdrant, webflow; document the asset origin | **1 day** |
| M Make MCP an MCP | M | cut read path, split worker, publish on schedule | **2 weeks** |
| R Research as a system | R | city briefs writer, developer profiles, own timer | **1 week** |
| D Delete `reaiupdate` | D | move 2 writers, then delete 66,599 LOC / 6.0 GB | **1 week** |
| Store | — | already exists, 394 MB, live | **done** |
| Scanner | — | already runs daily | **done** |
| P1 Publish the public route | P | verify React route publicly, delete 645 snapshots | **3–5 days** |
| P2 Classify the price sheets | P | 49 misclassified + never write a URL with nothing behind it | **2–3 days** |
| P3 Freshness gate | P | one predicate, one empty state | **2–3 days** |
| P4 Susi listing sync | P | re-trigger from the catalog; fix the empty body | **2–3 days** |
| S1 Name the store as the record | S | schema keys, `as_of`, provenance | **2–3 days** |
| S2 Scheduled publisher | S | store → tenant D1, idempotent, receipted | **3–5 days** |
| S4 Typed facts, E0→E5 | S | 1,148 HTML values, retire `RichBlock` | **1–2 weeks** |
| **U5 Isolate the sync** | U | publish 174 eligible, delete extract-on-read from the publish path | **3–4 days** |
| **U6 Validate before writing** | U | write-once identity/class, frozen price, one read-only report, 9 city fixes | **2–3 days** |
| **U7 Batch Susi** | U | 295 genuinely new, groups of 20 | **2–3 days** |
| **W Casamigo adapter** | W | revisions on both adapters, pure field map, one listing proven | **3–5 days** |
| **A1 Address backfill** | A | reverse-geocode 281 trusted pins | **1 day** |
| **A2 Unblock** | A | a missing pin stops blocking publication | **hours** |
| **A3 Agent resolution** | A | resolve / propose / escalate the 256 without a pin | **3–5 days** |
| E1–E3 Editorial | E | seam, `payload` adapter, state doc | **1 week** |
| C1 Synthesis | C | per-listing prose from typed facts | **1 week** |
| C2 Design rebuild | C | delete 505 lines of repair, rewire | **1 week** |

**The structural work is L + M + R + D: five weeks.** That is the answer to
"REAIupdate needs to die and MCP needs to be just an MCP", and it is a boundary
and a scheduler rather than a rewrite, because three of `reaiupdate`'s four jobs
are already replaced.

**Track P is 2–2.5 weeks and is the only part a customer sees.** It needs no
legacy work, no contract and no rebuild, so it runs in parallel from day one.
P4 is the newest and most concrete item in it: susimacdonald's listing sync is
chained to a Webflow trigger that stopped on 2026-09-07, so ~170 of its listings
are missing and its refreshes fail on an empty body (§5.5).

**Track S (contract) follows M,** because typing facts is only safe once
publication is automatic and the read path no longer extracts.

**Tracks U → W → A are one line of work, in that order, and they are the owner's
three goals.** U isolates and validates the extraction-to-Wix path on the site that
is already live; W repeats the proven contract on Casamigo; A removes the human from
the places where the answer is already known and leaves them only where it is not.
Each is days, not weeks, because none of them builds a component that does not exist:
U moves a read, W adds a receipt, A fills a field and relaxes a block.

The one thing that **cannot** be reordered is U5 before U7. A batch today would
publish 9 duplicate pages, flip 13 categories, blank 28 cities and move 128 prices
(§5.6). Those are not reasons to rewrite the adapter — they are the reason to run the
validation step the doc asks for before the write step.

**Track C is 3 weeks and should not start until P has shipped**, because C
improves pages that currently nobody sees.

Total, honestly: **about 9 weeks of structural work, but the structural tracks
overlap, and the first meaningful release is inside two weeks** rather than after
all of it. That ordering is the point.

### 17.2 What was over-estimated, and why it matters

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

### 17.3 What serves readers during the rebuild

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

### 17.4 Rollback

Each step is reversible, with **one exception that must be planned rather than
assumed**:

- **P1 (deleting the snapshots) is reversible, because they are in Git.** Revert
  the commit and `public/property/` returns. This is the reason to delete them in
  Git rather than from the build.
- Store and sync: the store is additive. Stop publishing and the tenant keeps its
  last copy, which is the previous version by construction (§8.5).
- Typed facts: dual-write (§10.5 E1) means the `-html` fields stay populated until
  E5, so a rollback is a read-path change, not a data recovery.
- Design: it is one branch of one repository. Revert the merge.
- Gate: it is a predicate. Turning it off restores the previous behaviour exactly.

The one irreversible step is E5, retiring the `-html` columns — which is
deliberately last and gated on E3 passing for every attribute.

---

## 18. Open questions

1. ~~**Cohort coverage.**~~ **Partially answered:** `market_snapshots` holds 3,431
   rows and `pulse_metrics` is populated per city. Still to measure: how many of
   the 365 published listings match a cohort row for their unit type. Run before
   the gate (§11) ships, because it decides how many listings get "cannot assess"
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

5. ~~**Where the research documents live.**~~ **Answered by §8.5:** they live in
   the store as `research_document` records keyed by kind and key, and are
   published into each tenant's D1 like every other fact. They are never copied
   into per-listing attributes, which is what created the staleness problem this
   design removes. Open sub-question: whether the city brief keeps its current
   market-desk endpoint as a second source, or is migrated wholesale.

6. **Bilingual.** Listings publish in en and es. Research documents are currently
   English with selected Spanish translations. Decide whether synthesis runs twice
   per listing (once per locale) or is translated from a single output, and record
   the cost difference.

7. **The rename in §16.2 A.** `content-platform` should become something like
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
   editorial system, the `payload` adapter in §16.2 C is the path, and it should be
   proven on a real Casamigo article rather than a test one.

---

---

## 19. What this explicitly does not do

- It does not regenerate every listing when the pipeline changes. Migration is a
  measured batch, then a decision.
- It does not introduce a new scheduler. City brief keeps its existing schedule;
  developer profiles get one monthly job; synthesis is event-triggered.
- It does not move business rules into the frontend. Every rule that can live where
  the data is created goes there.
- It does not treat "an LLM wrote it" as evidence that a section is current.

---

---

## 20. One-line summary

**The redesign is not live.** The public listing pages are 361 Webflow snapshots
committed to `public/`, and the React page — the memo chapters, the image
classification, all of it — only exists at a `noindex` preview URL. Shipping that
is the first job and it needs no legacy work (§5.2).

**There is no import cycle.** One real import, eleven lazy shared-utility imports,
and a shared `.env` file. `mcp/` already stands alone. The assumption that it
could not is what stopped two previous rebuilds (§1.3).

**The store already exists.** `mcp_catalog.db`, 394 MB, 46 tables, 408 of 468
listings mapped. It needs a name, a schedule and a publisher — not a rebuild (§8.5).

**The system is frozen because every change is expensive, not because anything is
broken.** The scanner, extraction and unit-type pricing all work. What makes a
change costly is 361 snapshots that block shipping, 3,695 lines of dead
`price_updater` still in the tree, 1,148 HTML values with a 505-line repair layer,
and a manual last mile (§1.3, §5).

**`price_updater` is dead and was replaced on purpose.** Price per m² by unit type
lives in `price_sqm` (412 developments, 752 under 90 days) and the listing shares
the developer's own sheet rather than drawing a price table. Delete the engine,
keep the replacement (§1.3, §16.2 F).

**Research is shared and slow; positioning is arithmetic; facts are extracted; only
the paragraph about this specific building is generated, and only when its inputs
change.** The frontend assembles these four things and repairs nothing.

**Design is a fixed component that renders whatever documents exist, and it is never
generated per listing.** Content and design are independent pipelines joined by a
read-only assembly, so a layout change never costs a regeneration and a content
refresh never risks a visual regression.

**One store as the record, and each consumer is a projection of it.**
`casamigo.net` reads its own D1 copy; `susimacdonald.com` receives **listings,
city guides and the weekly blog** through the Wix adapter from the same facts. That
adapter already exists and has published 195 listings — but its sync is triggered
by a Webflow publication that last ran on 2026-09-07, so it has been starved rather
than retired, and ~170 listings are missing (§5.5).

**Four systems, one job each, and `reaiupdate` dies.** Ingestion produces facts
(MCP worker), the catalog holds them (`mcp_catalog.db`), the MCP server only reads
them, publication projects them to Casamigo and Wix. Research writes documents
into the catalog like any other fact. `reaiupdate` is 66,599 lines and 6.0 GB that
received 14 commits after being declared legacy; after Tracks M, R and D it has no
callers, and deleting it is the proof the boundary is real (§7).

**A retirement that is not written down did not happen.** `price_updater` was
disabled on 2026-10-06 and the only record is one comment in a host crontab,
pointing at a document that does not exist. That is why the code looked live to a
reader with full access. Live or deleted, documented in the repository (§6.1).

**The three next goals are a migration, not a build.** Susi's extraction-to-Wix
path is isolated and validated (U5, U6), Casamigo repeats the same adapter contract
(W), and the last human step — the map point — is automated where the answer is
already known and escalated only where it is not (A). The adapter is one per
consumer; the receipts are the same table; nothing is rebuilt. The only ordering
constraint that matters is that a batch waits for the validation that came before it
(§5.6, §5.7, §5.9, §17.1).

