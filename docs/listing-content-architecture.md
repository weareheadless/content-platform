# Casamigo content and site architecture

Status: **proposal — build and test before migrating any listing.**
Written: 2026-12-01. Revised same day after mapping every repository involved.
Scope: how content is produced, stored and rendered for Casamigo listing pages,
and where each part of that lives across the repositories on this host.

This document is both the plan and the map.

**If you are picking this up cold, read in this order:**

1. **§1** — measure the `reaiupdate`/`mcp` cycle. Reading only. It decides whether
   the extraction pipeline is repaired or rebuilt, and nothing else should start
   before it is done.
2. **§2** — what each repository really is, and the one decision that shapes
   everything after it: listings are not articles.
3. **§5.5** — the store. This is the decision the rest depends on: a central store
   as the record, each tenant's D1 as a published copy. A website cannot read a
   central database at render, so any plan saying otherwise is unbuildable here.
4. **§10** — the order of work, and **§13** for effort and rollback.

The document exists in this shape because the pieces were spread across five
repositories, two of which nobody had named, and that confusion is itself a cause
of the unmaintainability it describes.

---

## 1. FIRST ACTION: measure the `reaiupdate` / `mcp` cycle

**Do this before anything else in this document.** It is reading, not surgery. It
decides whether the extraction pipeline is repaired or rebuilt, and everything
after it depends on that answer.

### 1.1 The situation, measured 2026-12-01

`/srv/content-platform` holds two Python trees that are supposed to be legacy and
replacement, but are mutually dependent:

| | `reaiupdate/` | `mcp/` |
| --- | --- | --- |
| Python files | 149 | 155 |
| Stated role | the older research/editorial pipeline | the MCP server |
| Actual role | research, editorial, Wix publishing, listing import | MCP server, scanner, extraction, jobs |
| Imports the other | 11 references | 34 references |

`mcp/` genuinely speaks MCP (`mcp.server.mcpserver`, stdio and streamable HTTP on
:8765), so its name is accurate. The failure is different: **it cannot run without
the legacy tree**, which is why it never became a standalone MCP.

Both sides also own overlapping work — price scanning, extraction and
classification exist in both (`mcp/mcp_server/scan_service.py`,
`price_sqm.py`, `extractor.py`, `classifier.py` versus
`reaiupdate/intelligence/`).

**A cycle cannot be retired.** Every attempt to delete one side breaks the other,
which is why this has stayed unfinished across two rebuild attempts.

### 1.2 The measurement to perform

Classify all 45 cross-references into three buckets. Write the result into this
section before writing any code.

1. **Shared utility** — config, db, llm chain, job service, logging. These are not
   business logic and can move into one shared package both sides import. Expected
   to be the majority.
2. **Duplicated logic** — the same job implemented on both sides (price scanning,
   extraction, classification). This is the real overlap and must be resolved to
   one owner.
3. **Accidental** — a single script reaching across for a helper it should own, or
   a leftover import after a function moved.

### 1.3 Deliverable of the measurement

A table in this document listing every reference with its bucket, and a verdict on
the central question:

> **Can the cycle be broken cheaply enough to keep the existing code, or does the
> extraction pipeline need rebuilding?**

### 1.4 Current position (recorded, to be tested by 1.2)

The working assumption is **rebuild, not repair**:

> Building something clean on top of this mess will not work. We need a clean
> pipeline writing to a database, from which listings are served to Casamigo, Wix,
> other websites, and MCP.

The reasoning that supports it: a cycle of 45 references between two 150-file
trees, with duplicated scanning and extraction on both sides, is not a seam to
tidy. Layering a new pipeline on top would inherit the tangle. But this position
is a hypothesis until 1.2 measures it — a cycle where 40 of the 45 are shared
utilities is a different proposition from one where they are duplicated business
logic. **Do not start a rebuild before the table in 1.3 exists.**

### 1.5 If the verdict is rebuild

The target shape, recorded now so the measurement has a destination to test
against:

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
published copy. See §5.5 for the full contract.

Properties this must hold:

- **One store, one copy per consumer that needs one.** Casamigo and future sites
  read a published copy in their own D1 (§5.5); MCP reads the store directly; Wix
  is written to by an adapter. No consumer owns the *pipeline*, and no website
  queries the store at render.
- **Extraction produces data, never prose** (§7.2). Prose is a separate step with
  its own inputs and its own gate.
- **No import cycle.** The pipeline is a library with no dependency on any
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
two-year-old price is not stale prose, it is a false claim (§8). That asymmetry is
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

**The test this design must pass:**

> If a component can be deleted by fixing something upstream, it is debt, not
> architecture.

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

---

## 5. The design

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

### 5.1 Research layer (shared, slow)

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

### 5.2 Computation layer (no model)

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

**Open question to resolve before migration** (§13): whether `pulse_metrics`
coverage is sufficient for every listing to get a cohort verdict, or whether some
listings fall back to the "no verdict" state.

### 5.3 Asset facts (per listing, deterministic)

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

### 5.4 Synthesis (per listing, generated, rare)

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

### 5.5 The store: where facts live, and where they are served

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

The existing importers already work this way. `import_listing_facts.py` reads from
an export and `POST`s facts to `https://www.casamigo.net/api/workspace/content`
with the tenant's bearer token. The push-a-copy model is therefore not new
invention — it is the model already in production, with the store inserted behind
it so that the copy is generated rather than scraped.

That also means the migration is incremental by construction: each fact can be
moved from "scraped and pushed" to "read from the store and pushed" without any
change to the consuming end, and without a fleet-wide cutover.

#### What the store must hold

Four kinds of record, with different lifetimes. Do not flatten them into one table.

| Record | Key | Written by | Lifespan |
| --- | --- | --- | --- |
| `source_document` | content hash | importer, once | permanent — the evidence |
| `listing_fact` | listing + key + as-of | extraction | superseded, never deleted |
| `research_document` | kind + key (city slug, developer) | research jobs | superseded, dated |
| `synthesis` | listing + inputs hash | synthesis | regenerated when inputs change |
| `publish_receipt` | tenant + version | sync | permanent — what was served, when |

Design rules:

- **Nothing is deleted, only superseded.** A price that changed is history, and the
  freshness gate (§8) needs to know when a fact was true.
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

## 6. Why this is cheaper and more maintainable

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

## 7. Extraction: three jobs, not one

This section is written to be executed, not admired. It records the measured state,
the split that must be respected, and the order to work in.

### 7.1 Measured state (2026-12-01)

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

Mixed with these are attributes that are already fine — `amenities` (357, plain
text), `neighbourhood-pois` (352, JSON), `price-per-sqm-by-typology` (229, JSON),
`bedrooms-min`/`max` (263/265, numbers), `price-from` (232), `delivery-status`
(346, text). The problem is not the storage. It is that there is no contract saying
which attributes are typed data and which are documents.

### 7.2 The three jobs that must stay separate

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
failures and its own consumers (§5.5). What it must own:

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
That is synthesis (§5.4). The moment extraction owns writing, it starts making
judgement calls and inherits the failure mode of the memo generator. Keep it out of
this pipeline entirely.

### 7.3 The dependency graph (enforce this)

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

### 7.4 Target contract for the five HTML attributes

The point is to delete `RichBlock` and the `!important` overrides, not to move them.
Each becomes typed values; the page renders them.

```
hoa:        { monthly: number, currency: string, sourceQuote: string, asOf: date }
closing:    { items: [{ label, amount, currency }], totalOneTime: number,
              estimatedPercentOfValue: number, recurring: { label, amount, currency },
              notes: string, asOf: date }
financing:  { plans: [{ label, downPercent, terms, notes }] }
intro:      plain prose, no markup
memo:       superseded by synthesis (§5.4) — do not migrate, retire
```

The closing-costs **calculator is not data**. It is one presentational component:
given `items`, a unit selector and a price, it computes the totals. Storing 332
copies of a program in the database is the defect; a single component is the fix.

`closing-costs-html` is the hardest and the highest value: it is the only one with
executable content, and the only one where the page currently injects script.

### 7.5 Migration sequence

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

### 7.6 Traps that already cost time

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

### 7.7 Acceptance for this section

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

## 8. Freshness: the gate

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

## 9. Build and test before migrating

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

## 10. Order of work (read this first after compaction)

Three pipelines are in scope: **extraction** (§7), **research/content** (§5), and
**design** (§11). They are not equally urgent and they are not independent, because
all three meet at one contract. Do them in this order.

### Why this order

**The measurement comes first, and it decides everything.** The
`reaiupdate`/`mcp` cycle (§1) determines whether the extraction pipeline is repaired
or rebuilt. Renaming directories or splitting repositories before that answer is
guessing, and the last two attempts at this stopped precisely because nobody had
measured the cycle.

**The contract comes first among the build steps, and it is shared.** Extraction produces typed facts;
research produces shared documents; synthesis produces prose; the design renders all
three. If the contract is not settled, every pipeline invents its own shapes and the
page grows a repair layer for each — which is exactly the 505 lines already written.

**Extraction is second, not last.** It holds the design layer hostage: 1,148 HTML
values, including 332 stored copies of a calculator. Until those are typed, "design
is free" is not true, no matter how clean the research pipeline is.

**Research is third.** It is the largest rewrite (a monolithic generator becoming
keyed sections) and the one with the most open questions. It is also the least
blocking, because the city brief already reads as a shared document at render.

**The gate ships whenever it is ready.** It is independent of all three and fixes an
active honesty defect on 171 listings. Do not let it wait behind a rewrite.

**Design is last, and then forever.** Once facts are typed and documents are shared,
the page becomes a component that composes them. After that, design changes cost one
commit and never a regeneration.

### The order

Two tracks run in parallel, because they do not touch each other: the
**articles track** (Wix, editorial) and the **listings track** (Casamigo).

```
STEP ZERO  (§1)  measure the reaiupdate/mcp cycle. Reading only. Blocks the
                 rebuild decision. Do not rename, split or delete before this.

ARTICLES TRACK                                (no listing risk)
A1. RENAME      content-platform split into editorial-briefs/ and listing-imports/
A2. SEAM        brief takes --tenant/--adapter; EDITORIAL_ADAPTERS is read (§12.2 C)
A3. ADAPTER     payload adapter, proven on one article
A4. STATE       site-agent-api documented as state (§12.2 D)

LISTINGS TRACK
0.  CONTRACT    typed shapes for facts, research docs, synthesis. No code runs.
1.  GATE        freshness rule live. Independent. Small. Ships alone.
2.  EXTRACTION  E0 to E5 (§7.5). Unblocks design.
3.  RESEARCH    city brief as-is; developer profile added; synthesis scoped and
                keyed. One listing end to end (§9, phases 1 to 3).
4.  DESIGN      rebuild the page against typed facts. Delete RichBlock,
                memo-voice, memo-sections, image-kind.
5.  FLEET       migrate only after a measured batch comparison.
```

A1–A4 are safe to do first and independently: they touch no listing, and A3 is the
step that proves "any site can use editorial". The listings track does not wait for
them, and must not absorb them.

### The single acceptance test for all of it

> **Change the visual presentation of any field. If that requires touching data,
> running extraction, or regenerating a listing, the architecture is not done.**

That test is worth more than any of the phase checklists, because it cannot be
satisfied by adding a layer.

### What I must not do

- Do not add a compensating layer in the frontend for an upstream defect. Every one
  added so far has had to be deleted later.
- Do not migrate the fleet before one listing works end to end with the repair layers
  **deleted**, not bypassed.
- Do not regenerate 365 listings to test a pipeline change. Use one, then ten.
- Do not let a clean-looking page hide stale evidence. The gate is not optional.

---

---

## 11. Pages and design are a separate pipeline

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
  it is not (this is what makes the gate of §8 possible).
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

The **assembly** in §5: at render, the page reads the listing's facts, the shared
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

## 12. The restructure, done once

This is the part that answers "make it clean and manageable". It is deliberately
small: renaming, moving, and deleting. No new system.

### 12.1 The target

```
PLATFORM      site-agent          how content becomes a site; the runtime
WRITER        editorial           brief in, article out, adapter to a destination
RESEARCH      content-platform    where evidence comes from (renamed, see below)
TENANT        casamigo-web        one site: design, composition, content
STATE         site-agent-api      runtime data, backed up, never a codebase
```

Each has one job and one reason to change. Content never moves upward into the
platform; design never moves upward into the writer.

### 12.2 The moves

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
`generate_investment_brief.py` is replaced by §5.4 synthesis. Migrating its HTML
(§7.4) would preserve the thing this plan removes.

### 12.3 What stays separate, and why

**Listings are not articles** (§2.3). Editorial writes articles for Wix now and
other sites later. Listings keep their own pipeline, contract and gate. They may
converge later — when they do, a listing arrives as a brief shape plus a `payload`
adapter, not as a fourth system.

### 12.4 Order, and what must not happen

1. Rename and split directories (11.2 A, B). No behaviour change.
2. Finish the dispatch seam (11.2 C). Articles only; listings untouched.
3. `payload` adapter, proven on one article for a Casamigo route.
4. Document state (11.2 D).
5. Then the listing work in §10.

**Must not happen:** moving listing generation into `casamigo-web` (each site
would then carry its own pipeline); adding a second editorial system for Casamigo;
or a bulk repository reorganisation before one article has been published through
a non-Wix adapter.

### 12.5 Acceptance

- [ ] No script hardcodes a tenant or an adapter id.
- [ ] `EDITORIAL_ADAPTERS` is read by something.
- [ ] One article publishes through the `payload` adapter to a Casamigo route.
- [ ] A Casamigo import change does not touch a Wix editorial file, and the reverse.
- [ ] `site-agent-api` has a README saying it is state.
- [ ] Nothing in the tenant repository generates content.

---

---

## 13. Scale, effort, and what runs meanwhile

Two questions a plan has to answer and this one did not: how big is the rebuild,
and what serves readers while it happens.

### 13.1 Effort, as an order of magnitude

Estimates are ranges because they are honest ranges, not because they are vague.
They assume one person working steadily and exclude review latency.

| Work | Scope | Rough effort |
| --- | --- | --- |
| §1 cycle measurement | reading 45 references, writing the table | 1 day |
| Store schema + migrations | 5 record types, keys, as-of columns | 2–3 days |
| Extraction rewrite | read 1 document type → typed facts, idempotent | 1–2 weeks |
| Sync to tenant D1 | idempotent publish, receipts, failure handling | 3–5 days |
| Gate (§8) | one predicate, one empty state, whole catalogue | 2–3 days |
| One listing end to end | contract, synthesis, page with repair layers deleted | 1 week |
| Media classification backfill | 3,223 records, write `sourceKind` | 2–4 days |
| Design rebuild against typed facts | delete 505 lines, rewire components | 1 week |

**Roughly 6–8 weeks** for the listings track to the point where one listing works
end to end and the gate is live. Not a fortnight, not a season. The articles track
(§12) is a separate 1–2 weeks and blocks nothing.

The number that matters is not the total: it is that **every row above is
independently shippable.** Nothing requires the whole 8 weeks before producing
value, which is the property the previous attempt lacked.

### 13.2 What serves readers during the rebuild

The old trees keep serving, unmodified, for the whole period. This is not
hand-waving: nothing in this plan requires changing the render path of a live
listing.

- The current pipeline keeps producing memos. They remain wrong where the evidence
  is stale — which the gate (§8) fixes inside the first week, independently.
- New facts move to the store and are published to tenant D1 behind the existing
  Payload contract, so pages do not change during migration.
- The design rebuild is last and happens against a page that already has typed
  facts.

**The ordering exists so there is no moment where listings are half-migrated.**
At every stage the site serves either the old shape or the new shape, never a
mixture of both at the same URL.

### 13.3 Rollback

Each step is reversible without a fleet operation:

- Store and sync: the store is additive. Stop publishing and the tenant keeps its
  last copy, which is the previous version by construction (§5.5).
- Typed facts: dual-write (§7.5 E1) means the `-html` fields stay populated until
  E5, so a rollback is a read-path change, not a data recovery.
- Design: it is one branch of one repository. Revert the merge.
- Gate: it is a predicate. Turning it off restores the previous behaviour exactly.

The one irreversible step is E5, retiring the `-html` columns — which is
deliberately last and gated on E3 passing for every attribute.

---

## 14. Open questions

1. **Cohort coverage.** How many of the 365 listings have a usable
   `pulse_metrics` row for their unit type and city? Listings without one cannot
   get a cohort verdict and need the "no verdict" state. Measure before Phase 2.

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

5. ~~**Where the research documents live.**~~ **Answered by §5.5:** they live in
   the store as `research_document` records keyed by kind and key, and are
   published into each tenant's D1 like every other fact. They are never copied
   into per-listing attributes, which is what created the staleness problem this
   design removes. Open sub-question: whether the city brief keeps its current
   market-desk endpoint as a second source, or is migrated wholesale.

6. **Bilingual.** Listings publish in en and es. Research documents are currently
   English with selected Spanish translations. Decide whether synthesis runs twice
   per listing (once per locale) or is translated from a single output, and record
   the cost difference.

7. **The rename in §12.2 A.** `content-platform` should become something like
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
   editorial system, the `payload` adapter in §12.2 C is the path, and it should be
   proven on a real Casamigo article rather than a test one.

---

---

## 15. What this explicitly does not do

- It does not regenerate every listing when the pipeline changes. Migration is a
  measured batch, then a decision.
- It does not introduce a new scheduler. City brief keeps its existing schedule;
  developer profiles get one monthly job; synthesis is event-triggered.
- It does not move business rules into the frontend. Every rule that can live where
  the data is created goes there.
- It does not treat "an LLM wrote it" as evidence that a section is current.

---

---

## 16. One-line summary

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

