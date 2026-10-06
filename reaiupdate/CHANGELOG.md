# Changelog

Notable changes to the project, newest first. Dates are release dates.

## 2026-09-28 — Related reading and property card fit

**Commits:** `695b694f`, `baee278f`

### Added
- Related reading on city pages: guides from the Collections collection whose
  `city` reference matches the page, rendered with their bilingual title,
  summary, image and the localized `/collections/...` route. The section hides
  itself when a city has no guides (Akumal, Bacalar, Cancún, Holbox, Mahahual).
- Weekly pipeline fetches the Collections guide set once per run and passes the
  city-matched subset to the package builder.

### Fixed
- Property cards: Webflow's Rich Text default capped figures at 60% width, so
  the shortlist image occupied only part of the card. Listing media and body
  now fill the card, with a uniform 4:3 image crop.

### Known gap
- The separate Blog Posts collection (`post`) has no city or Collections
  reference, so it cannot be related to a city without a schema change. The
  smallest change would be a `city` reference (or a Collections → Blog Posts
  multi-reference); until then, only Collections guides are integrated.

## 2026-09-28 — City Brief presentation v2026.09.28

**Tag:** `v2026.09.28-city-presentation` (commit `a0574ab3`)
**Published:** 10 active city briefs, English and Spanish CMS variants, plus the shared reading-layer stylesheet.

### Added
- Bounded presentation model (`webflow/city_brochure_presentation.py`): public, dated, directly-linked news only; city-scope price observations; availability signals marked explicitly non-exclusive.
- Sample-weighted history chart per currency: separate readings (no trend line), hollow bars for thin samples (<5 observations), shaded band for readings with ≥20 observations, headline stat for the latest robust reading.
- Topic cards for investment position, deep market context, and regulatory outlook; every sentence is routed into exactly one topic so the text is re-grouped but never dropped.
- Focus-area dossiers: signal chip, labelled stats, lead paragraph and bullets, replacing the decorative scale bar.
- Reading-layer styles for the chart, topic cards, news hierarchy and focus dossiers, deployed with a content-hashed copy.
- QA evidence directory `qa/city-brief/2026-09-28-city-presentation-v2/` (manifest, approval, browser results, screenshots).

### Changed
- The shared page template is now tracked in Git (`templates/city_brochure_page.html`); generated pages under `/CASAMIGO/personal/` are outputs.
- Updates section renders one lead story plus compact rows; the raw URL line was removed and “why it matters” is a single sentence.
- Focus heading changed from “Only where the data is usable.” to “The areas worth a closer look.”; shortlist heading from “The current N.” to “Selected for this brief.”
- Publishing now covers all ten cities in both locales via the Webflow MCP publish flow, verified by live readback and browser checks at 320/390/768/1440 px.

### Removed
- Internal pipeline ledger from the public page; operational records stay in the audit export.
- Fake 3/6/12-month “Unavailable” history rails and the combined city/global history table.
- Availability composition bar for overlapping development-level counts (percentages only appear for a source-verified partition).

## 2026-09-28 — Bilingual City Brief pipeline

**Commits:** `a848996e`, `d61f94f4`, `4bdc63f0`, `d61c9812`, `07d65761`

- Added the weekly grounded-research pipeline that builds city packages, field payloads and generated pages, and stages English/Spanish CMS content with backups and readback verification.
- Added the brand-aligned brochure reading layer, hosted as a single stylesheet with an extensionless cache-bypassing URL.
- Added the availability composition prototype, later corrected by the bounded presentation model.

## 2026-09-08 — City intelligence package boundary

**Commit:** `e3e758de`

- Added the isolated city intelligence package boundary used by the weekly refresh.
