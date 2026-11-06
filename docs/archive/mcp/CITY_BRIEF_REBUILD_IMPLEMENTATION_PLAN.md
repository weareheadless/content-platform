# City Brief rebuild: implementation and release contract

## Read first — the presentation brief

Build **a beautiful city presentation page**, using the weekly research we already generate. This is a bounded presentation repair, not a new platform or a speculative analytics project. Reuse existing infrastructure. The detailed sections below are implementation checks, not permission to expand the scope.

### What the reader should experience

Within the opening screen, understand the city, the current market position, and a few useful facts. Scrolling should reveal short, meaningfully titled research cards, a compact view of the history already available, genuine linked articles, neighborhood context, and attractive property cards. Orange and black establish the brand; white space separates content without creating empty screens.

The page must feel deliberately composed whether a weekly package is short or long. Every card has a reason to exist. Every section has a distinct job. No section becomes a dumping ground for whatever the generator returns.

### Editorial responsibility belongs to the implementer

The user must not have to enumerate obvious brochure mistakes. Apply these rules to **every** generated component, including ones not explicitly named elsewhere in this plan:

1. **Reader relevance:** Include findings that help someone understand the city or evaluate property decisions. Operational events, processing records, raw samples, and debugging metadata stay outside the brochure.
2. **Proportion:** Give content space according to its importance and length. Five modest articles are five compact entries, not five hero blocks. A missing value gets a short explanation, not a large empty panel.
3. **Coherent grouping:** Break extensive research into genuine subjects with descriptive headings. Preserve useful facts and qualifications without duplicating the same thesis or putting one sentence in every box.
4. **Appropriate representation:** Use text cards for text, labelled values for isolated numbers, and graphics only for valid relationships. Do not manufacture a chart, rank, timeline, or progress indicator to appear visual.
5. **Reader-facing language:** Say what the information means. Do not prominently expose terms such as “current packet,” “pipeline records,” or “coverage threshold.” Put necessary methodology in concise supporting copy.
6. **Complete reading experience:** Useful content is visible; full evidence is accessible separately. Neither a multi-screen raw table nor collapsed core research is acceptable.
7. **Weekly adaptability:** Content controls the number and height of cards. The template must handle missing fields, long translations, and different article/property counts without CSS patches or current-week assumptions.
8. **Whole-page quality:** A technically rendered component is not a finished page. Review hierarchy, density, spacing, transitions, images, sources, and mobile reading from the first screen through the footer.

### Clear pass/fail examples

| Acceptable | Reject before showing the user |
|---|---|
| A short market summary followed by distinct research topics | The same thesis repeated in several large boxes |
| A compact dated view of the month's available observations | Hundreds of raw rows, or waiting three months to show anything |
| A few linked article rows with concise context | Huge mostly empty news cards or unlinked inventory notifications |
| Neighborhood commentary plus whatever reliable metrics exist | Removing useful commentary because a chart cannot be drawn |
| A valid composition or clearly labelled counts | Normalizing overlapping categories to create a false 100% total |
| Property images and facts aligned within consistent gutters | A black expanse, clipped images, broken margins, or tiny text |
| Short uncertainty labels next to the relevant data | Large repeated “Unavailable” panels or unexplained percentages |

### Work sequence — keep it simple

1. Inspect the real data and resolve the missing article/Collections integration.
2. Build the complete brochure locally with one tracked template and stylesheet.
3. Open **the whole page** in Playwright, inspect full-page and section screenshots on desktop/mobile, and fix every obvious presentation defect.
4. Show the complete preview for approval; publish only that approved candidate.

Do not ask the user whether a raw audit dump, unlinked pipeline feed, or five screens of empty space belongs in a brochure. It does not. Correct it before delivery. The tests and release checks below support this editorial responsibility; they do not replace it.

## 1. Mission

Present weekly-generated city information as a premium, readable Casamigo brochure: detailed, granular, visually organized, and easy to scan. This is not a raw-data dashboard and not an instruction to turn every paragraph into a chart.

Use meaningful text cards, compact article lists, well-labelled metrics, and simple graphics where justified. Retain useful information without walls of text, enormous empty cards, or hidden core content.

**Do not edit or publish production while exploring the design. Build and review one complete production-style preview first.**

## 2. Non-negotiable requirements

- Use Casamigo orange `#ff6314`, black, white, and restrained neutrals. Preserve the site's typography and identity.
- Text is legitimate brochure content. Organize it into coherent, titled passages rather than forcing it into charts or arbitrary sentence boxes.
- Core research must not require expanding accordions.
- Do not stretch short cards to match unrelated long cards. Do not use large minimum heights to manufacture visual impact.
- Do not expose raw pipeline records as editorial news.
- Preserve real researched articles and their source links.
- Implement the actual Cities → Collections → Blog Posts relationship.
- The renderer must work across cities, languages, future years, and changing weekly content. No hardcoded current-week stories, city names, milestone dates, or fixed article counts.
- Missing numeric data must not suppress useful qualitative information.
- Do not compare different currencies or incomparable price bases.
- Do not normalize inconsistent availability counts into a misleading stacked chart.
- Do not publish without full-page browser evidence and approval of the exact candidate build.

## 3. Why the previous implementation failed

### The hundreds-row table

The table was an attempt to retain every observation after removing collapsed sections. That confused **data preservation** with **reader-facing presentation**. It mixed city, global, and neighborhood observations into a large audit dump and buried the useful parts of the brochure.

The raw rows remain valuable for reproducibility, debugging, and deeper analysis. Their proper destination is a downloadable CSV/JSON or a separate evidence page—not the main brochure.

Replace the table with a compact available-history panel, a short coverage explanation, and a link to the full underlying evidence. Preserve the source records; remove the dump from the brochure.

### Other regressions to prevent

- Toggling text visibility did not create a good brochure.
- Unlinked inventory events displaced actual researched articles.
- CSS overrides conflicted with full-width sections and Webflow Rich Text rules.
- Mixed-currency values were charted and then given misleading ranks.
- A composition chart used counts totalling 362 against 360 developments.
- Screenshots of isolated sections and selector counts were presented as whole-page visual validation.
- The shared renderer lived outside Git while only stylesheet changes were committed.

## 4. Starting points: inspect, do not assume

| Surface | Current known location |
|---|---|
| Shared HTML shell | `/CASAMIGO/personal/playa-del-carmen.html` |
| Generated city pages | `/CASAMIGO/personal/<slug>.html` |
| Weekly packages | `/REAIupdate/data/<slug>_city_brochure_package.json` |
| Embedding helper | `/REAIupdate/scripts/refresh_city_brochure.py` |
| Weekly orchestration | `/REAIupdate/scripts/refresh_city_brochures_weekly.py` |
| CMS staging/localization | `/REAIupdate/scripts/push_city_brochure_html.py` |
| Brochure CSS | `/REAIupdate/templates/city_brochure.css` |
| CSS deployment | `/REAIupdate/scripts/publish_city_reading_layer.py` |
| Structured data | `/REAIupdate/webflow/city_intelligence_mcp.py` |
| Research integration | `/REAIupdate/webflow/city_research_gemini.py` |
| Existing matched-price logic | `/MCP/mcp_server/price_trends.py` |
| Webflow site | `686dd0040aa32faae15482d1` |
| Cities collection | `686dd0050aa32faae1548387` |
| Cities template | `686dd0050aa32faae1548323` |
| Collections collection | `69f2705abe4293dbfe91e75b` |
| Blog Posts collection | `699cafd2cd3b797e4cf32c89` |
| Current hosted stylesheet | `https://static.casamigo.net/city-css/reading-layer` |

Re-discover schemas and identifiers before writes. Use Webflow MCP's guide and site-specific instructions. Its custom-code tools support reading/writing head and footer blocks: do not assume manual user intervention is required. Full-block writes require exact preservation and backups.

## 5. Phase A — Baseline, recovery, and content inventory

1. Record Git status and current revisions without exposing secrets.
2. Capture timestamped backups of current EN/ES CMS content, template structure, custom code, stylesheet embed, served CSS, and relevant deployment configuration.
3. Record a checksum for each backed-up artifact. Never rely on a backup file that was created once and skipped on subsequent deployments.
4. Capture the current full page and every section at desktop and mobile sizes.
5. Inventory research passages, source URLs, CMS article relationships, property IDs, metrics, and section heights for every city.
6. Select representative dense, sparse, mixed-currency, long-title, missing-image, and Spanish cases.

Deliverable: `baseline.md`, recoverable snapshots, and a content/source inventory. Production remains unchanged during this phase.

## 6. Phase B — Repair editorial content and Collections integration

### Separate content types

**City research:** thesis, investment position, demand, supply, regulation, neighborhood commentary, tailwinds, and headwinds.

**Editorial articles:** external researched articles with canonical source links, plus published Casamigo Blog Posts associated through the real Collections relationships.

**Operational records:** scanner events, inventory extraction notifications, price-list ingestion, and pipeline logs. Keep these outside the brochure. Do not insert an unlinked “pipeline ledger” as filler or call it news. A relevant source document may be linked in a separate, intentionally designed evidence feature if approved.

### Trace missing articles end to end

Audit:

```text
Saved raw research → normalization → package → filtering → CMS HTML → public page
```

Compare raw research artifacts and prior packages, not just the current merged `news` array. Inspect `research.news`, source-type normalization, dates, grounding redirects, deduplication, keyword filters, and item caps.

Broad filters that reject articles merely for mentioning hotels, tourism, Airbnb, or rentals can remove relevant market reporting. Relevance must be established from the article and its context, not a blanket keyword ban.

Produce an article inventory with a retained/rejected status and explicit reason per item. Do not claim lost articles are restored simply because the card count increased.

### Resolve the CMS relationship

1. Inspect Cities, Collections, and Blog Posts schemas and representative records.
2. Identify actual reference/multi-reference fields and the direction of each relationship.
3. Resolve city ID → associated Collections → associated Blog Posts.
4. Handle pagination, deduplication by item ID, editorial ordering, publication status, archives, and localization.
5. Derive URLs from actual routes and slugs; verify them. Do not invent `/blog`, `/collections`, or a city filter URL.
6. If a relationship is missing, propose the smallest schema change before writing.
7. Do not substitute title keyword matching for a missing relationship.

Return article ID, title, summary, published date, image/alt where available, canonical URL, locale, source Collection ID, and relation provenance.

Acceptance: eligible articles appear or have documented exclusion reasons; unpublished records are not publicly linked; operational items never consume article slots.

## 7. Phase C — Tracked template and presentation contract

Move the real shared template and rendering logic into version control. `/CASAMIGO/personal/*.html` become generated outputs, not the only source of business logic.

Suggested structure, adapted to repository conventions:

```text
templates/city_brief/{page.html,city_brief.css,city_brief.js}
webflow/city_brief_presenter.py
webflow/city_article_resolver.py
tests/fixtures/city_briefs/
tests/test_city_brief_presenter.py
tests/test_city_article_resolver.py
tests/test_city_brief_browser.py
```

Keep the full research package immutable. Build a separate presentation model with:

```text
identity / market_summary / metric_tiles / research_topics
coverage / available_history / neighborhoods
researched_articles / related_blog_posts / selected_properties
```

Every material number or passage must retain its source field/record, date, unit/currency, and evidence references where supplied.

### Text organization

Prefer structured research topics containing a title, short lead, supporting passages, qualifications, and source IDs. For legacy prose, group coherent paragraphs conservatively and losslessly. Preserve order, decimals, abbreviations, URLs, and qualifications.

If AI structures prose, run it during generation, validate against the source, and retain the original. Do not silently summarize away facts or create misleading titles.

## 8. Data-responsive layout and generated CSS

Use one scoped, reusable stylesheet and semantic components. Do not generate a new ad-hoc stylesheet for each city or week.

The generated markup selects component variants according to actual data shape and content density:

| Input condition | Required presentation |
|---|---|
| One short article | Compact article row, not an empty two-column grid |
| Five or more articles | Compact editorial list/grid, not five hero-sized blocks |
| Long research topic | Coherent subtopic cards with descriptive headings |
| Short research topic | Small content-height card |
| Useful text, missing metric | Text card remains; omit only the unsupported graphic |
| Mixed currencies | Explicit currency groups or labelled values; no shared rank/scale |
| Single-category valid composition | Show an honest 100% bar, not a hidden section |
| Missing composition total | Explain available counts without inventing a denominator |
| One historical reading | A dated reading card, not an empty trend chart |
| Several non-comparable readings | Compact dated observations, not appreciation claims |
| No image | Deliberate text-led card; no broken-image space |
| Long Spanish text | Natural wrapping and responsive reflow |

Use responsive Grid/Flexbox with `minmax(0, 1fr)`, content-driven heights, appropriate `auto-fit`, and explicit mobile layouts. Avoid fixed item-count selectors and layout dependencies on particular titles.

Consolidate conflicting CSS rather than appending another override stack. Test inside the actual Webflow wrapper, including Rich Text image rules and runtime-injected styles. Own section gutters explicitly; do not let a generic section rule override a full-width section.

Acceptance: different data densities alter layout gracefully without a developer editing CSS, hiding valid information, or adding empty filler.

## 9. Phase D — Brochure design

### Visual system

- Orange for intentional emphasis, selected surfaces, numerical highlights, and actions—not just tiny eyebrows.
- Black for typography and restrained contrast panels, not a multi-screen black field.
- White and light neutrals for reading surfaces.
- Green/red only where their meaning is explicit.
- Keep existing site typefaces; readable body text, clear card headings, tabular numbers, and consistent gutters.
- Section titles should orient the reader, not consume most of a viewport.
- No fixed-height text cards or unnecessary equal-height stretching.

### Suggested reading order

1. City identity, concise market summary, useful metric tiles.
2. Market read: investment, demand, supply, and regulation in coherent cards.
3. Current pricing/coverage plus the available-history view.
4. Related editorial reading: researched articles and Collections-linked Blog Posts.
5. Neighborhoods: useful commentary and supported metrics.
6. Selected properties: contained spacing, correctly sized imagery, compact facts, clear links.
7. Short methodology/source note with access to the full evidence export.

Adjust the composition after whole-page review. Do not add sections just to satisfy a decorative template.

### Research cards

Each card has a descriptive title, a short lead, and a few coherent supporting passages or bullets. Keep qualifications adjacent to the relevant claim. Split long topics by meaning, not arbitrary character counts. Avoid repeating the thesis across hero, summary, and several cards.

### Articles

For five articles, prefer a compact list or one modest feature plus small rows. Display title, source/date, short relevance text, and a clear link. Avoid huge thumbnail-less blocks and duplicate title/summary copy. Preserve full records separately; the brochure is a reading guide, not a copy of every article.

### Properties

Ensure imagery fills its intended container despite Webflow Rich Text defaults. Use consistent gutters and content-height cards. Handle missing media intentionally. Do not infer price/m² from unrelated min-price and min-area fields. Preserve property identities and canonical links.

## 10. Show the month of history we already have

**Do not wait for a three-month window before displaying useful historical information.**

The main historical component defaults to **Available history**, using the real first/last dates and the latest valid observations. Its heading and labels are generated from the data—not hardcoded to August/September 2026 or “one month.”

### Inspect and derive the correct series

1. Inspect the full historical store read-only, not only the truncated package array.
2. Establish timestamps, source/effective dates, currency, price basis, geography, development identity, and duplicate captures.
3. Deduplicate repeated captures of the same source before counting independent evidence.
4. Determine whether a matched-development/unit-type comparison can be computed across the currently available dates.
5. Apply documented freshness and coverage rules. Silence is not proof of an unchanged price.

### Choose the honest presentation

**A. Comparable history is available:** show a small line/step chart or paired start/end comparison for the actual available interval. Show dates, currency/basis, matched-development count, and absolute/percentage change only when valid.

**B. Only changing-sample observations exist:** still display the history. Use a compact set of dated readings or unconnected points, labelled “Observed catalog medians,” with sample size per reading. Do not connect unlike samples into an apparent appreciation index. Explain briefly that changes can reflect sample composition. Do not publish an investment-return delta from those readings.

**C. Only one reading exists:** show the reading, date, and coverage as a designed card. No fake trend, zero-change value, or empty plot.

**D. No valid readings exist:** preserve the current metrics and qualitative context. State the missing history briefly without a large empty component.

City history stays separate from global benchmarks. Never fill a city gap with a global series. If units/currencies differ, separate the series; do not silently convert.

### Time windows

- Default: Available history.
- Add 1 month, 3 months, 6 months, 1 year, and longer periods when actual date coverage and comparability support them.
- One calendar month is not “four captures”; three months is not “14 captures.” Multiple records can be from the same day.
- Unsupported longer windows may be shown as compact disabled labels with the actual coverage explanation, not three large identical “Unavailable” boxes.
- No “progress to a valid index” rail based on record count.
- A static CMS render must expose the useful default interval without requiring JavaScript. Optional controls are progressive enhancement, not a dependency for reading the data.

### Keep the brochure compact

The history panel contains a concise visualization or dated readings, current/first observation context, and coverage. For a dense series, apply a documented chronological sampling/aggregation method without losing the underlying export or concealing significant extrema.

The complete history remains downloadable or available on a separate evidence page. Do not place the combined city/global/neighborhood historical table on the main page.

Acceptance: a city with approximately one month of data shows meaningful dated history now; adding another week updates the same component automatically; longer windows become available based on actual evidence, not a hardcoded date or row count.

## 11. Availability composition must be mathematically valid

Do not preserve the current four-part normalization merely because it looks correct. The observed discrepancy (362 memberships against 360 developments) requires inspection of the upstream classification.

Preferred: derive mutually exclusive categories from development-level records, with each development counted exactly once.

If that cannot be established, use a verified binary pricing-coverage partition—priced versus unpriced—and label it pricing coverage. Show overlapping “limited” or “sold out” counts separately rather than stacking them.

Requirements:
- Counts sum exactly to the stated denominator.
- Missing is not zero.
- Inconsistent data falls back to labelled counts with a warning, not normalized percentages.
- A one-category 100% composition remains visible.
- Small nonzero shares use suitable precision or `<1%`, not `0%`.
- Accessible text conveys every segment value.

## 12. Phase E — Enforce full-page Playwright review

**A promise to use Playwright is insufficient. Build an evidence-producing release gate.**

### Required test matrix

Use real representative packages plus synthetic variation fixtures:
- Dense, sparse, mixed-currency, missing-image, and long-text cases.
- Zero, one, five, and many articles.
- EN and ES.
- Viewports: 320px, 390px, 768px, and 1440px.
- A future-dated fixture to prove there are no current-year or current-story dependencies.

### Browser capture procedure

For each required case:
1. Load the complete page in the production-style Webflow shell.
2. Wait for application readiness and fonts; detect loading/error placeholders.
3. Disable smooth scrolling/animations for deterministic capture.
4. Scroll through the **entire document**, waiting for lazy media at every stage.
5. Return to the top, then capture a full-page screenshot.
6. Capture viewport-sized screenshots of every section, including the footer boundary. Full-page images alone can be scaled too small to reveal defects.
7. Capture key sections with their real desktop/mobile surroundings, not only clipped element crops.
8. Test article/property links, keyboard focus, and any controls. Do not submit live forms.
9. Record console errors, failed assets, clipping/overflow, image dimensions, section/card heights, and the final CSS checksum.

### The AI must actually inspect the images

After capture, open the images with the available image/vision tool. Review every section for:
- Walls of text and oversized headings.
- Tall empty cards or multi-screen blank areas.
- Giant article blocks for tiny summaries.
- Raw tables dominating the document.
- Broken property images, margins, contrast, or card alignment.
- Source readability, localized wrapping, and the whole page's visual rhythm.

Write a screenshot-by-screenshot review with the image path, defects found, fixes made, and remaining concerns. “Looks good,” selector counts, and HTTP 200 are not sufficient evidence.

### Required QA artifacts

Store under a candidate-specific artifact directory:

```text
qa/city-brief/<build-id>/
    manifest.json
    content-inventory.json
    source-reconciliation.json
    browser-results.json
    screenshots/<city>/<locale>/<viewport>/<section>.png
    screenshots/<city>/<locale>/<viewport>/full-page.png
    visual-review.md
    approval.json
```

`manifest.json` records the template/CSS/data hashes, Git revision plus working-tree state, fixture identifiers, dimensions, timestamps, screenshot paths, test results, and preview URLs. Exclude secrets and personal data.

### Publication gate

Implement one release entry point that refuses to publish unless:
- The required test/capture matrix is complete.
- Content/source checks and numerical checks pass.
- Full-page AND per-section screenshots exist for the candidate.
- `visual-review.md` lists the images reviewed and no unresolved blocking defects.
- User approval is recorded for the exact candidate hashes.
- The current files still match those hashes.

The AI may produce the review, but must not invent user approval. Any subsequent code, CSS, content, or translation change invalidates approval and requires the affected checks and review again.

A local script cannot physically prevent someone using an unrelated API token or MCP tool directly. Therefore require all deployments to use this release entry point; where feasible, limit production publishing credentials to the deployment job. Do not claim screenshots alone guarantee design quality. **Human approval of the complete candidate is the final visual gate.**

## 13. Automated regression tests

- Research content and qualifications survive transformation.
- Decimal values, URLs, abbreviations, and trailing clauses remain intact.
- Collections relationships resolve and publish-state/locale rules are honored.
- Every eligible researched article is reconciled against the output.
- Internal records do not displace sourced editorial content.
- Missing metrics do not remove useful text.
- Compositions reconcile exactly; mixed currencies are not ranked or charted together.
- Available-history mode works immediately with a short series and with one reading.
- Calendar windows are based on dates, not record counts.
- No raw history table or unlinked pipeline ledger appears on the main page.
- Sparse/dense/future-year fixtures render without hardcoded layout assumptions.
- No horizontal overflow, clipping, broken imagery, or hidden core content.
- The brochure CSS does not change homepage/property-page components outside its scope.

## 14. Asset delivery and rapid validation

Use content-hashed CSS assets for approved releases and keep the prior version for rollback. New filenames avoid browser and edge-cache ambiguity immediately.

Deploy process:
1. Build and write the asset atomically.
2. Verify the public asset's bytes/checksum and MIME type.
3. Update the Cities template stylesheet reference through Webflow MCP.
4. Read back the reference.
5. Publish with the agreed scope.
6. Verify the public page requests and receives that exact asset.

An extensionless short-cache URL may remain useful for private previews, but production validation must be checksum-based. Do not tell the user to wait hours or assume a fresh curl response means every browser has refreshed.

Do not mutate the stylesheet currently linked by production while a candidate is still under review.

## 15. Controlled rollout

1. Finish baseline, article trace, Collections resolver, and tracked presentation source.
2. Build complete production-style previews for the matrix.
3. Run automated tests, capture the full pages, and inspect the actual images.
4. Present the candidate preview and visual review to the user.
5. Obtain explicit approval of that build.
6. Take fresh timestamped release backups.
7. Stage a pilot city in EN and ES; verify exact readback and source links.
8. Publish the approved pilot with the narrowest supported scope.
9. Capture and inspect the actual public pilot, including the entire page.
10. Roll out remaining cities only after the pilot passes.
11. Verify all published locale variants and smoke-test unaffected pages.
12. Commit the real template, renderer, CSS, tests, deploy logic, and documentation—never secrets or runtime credentials.

If a template change requires a full-site publish, explicitly state that broader scope before executing it. Do not silently publish unrelated staged content.

## 16. Definition of done

- [ ] Cohesive orange/black/white brochure, not a report dump.
- [ ] Detailed research organized into meaningful readable cards.
- [ ] No accordions hiding core research and no giant empty blocks.
- [ ] Real researched articles retained and linked.
- [ ] Cities → Collections → Blog Posts integration verified.
- [ ] No unlinked internal pipeline ledger in the brochure.
- [ ] Existing short history displayed usefully now, without waiting for three months.
- [ ] Historical comparisons and availability visuals are mathematically honest.
- [ ] Full historical records preserved through export/separate evidence access.
- [ ] Layout adapts to content density, missing values, localization, and future weeks.
- [ ] Selected properties have correct imagery, spacing, and links.
- [ ] Full-page and every-section Playwright images captured AND reviewed.
- [ ] User-approved candidate hashes match the deployed release.
- [ ] Asset freshness is verified without an hours-long wait.
- [ ] Rollback works and all source code is tracked.

## Execution instruction to the coding AI

Start with the baseline audit, missing-article trace, and Collections schema—not another CSS patch. Implement a data-responsive presentation model and one complete brochure preview. Include the month of history already available using honest dated readings or a valid comparable series. Build the browser evidence gate before publication. Do not claim completion based on isolated screenshots, item counts, or HTTP status codes. Do not publish exploratory changes across all cities.
