# Casamigo MCP — Normalization Spec

> **Status:** Design (locked 2026-08-01)
> **Companion to:** [`../docs/ARCHITECTURE.md`](../docs/ARCHITECTURE.md) (overall design)
>
> This is the **single source of truth** for how every field is normalized.
> All normalization lives in one documented module — do not scatter it.

---

## 1. Amenities — canonical vocabulary

Brochures return free-text amenities in EN/ES. Map synonyms → a **canonical set**.
Filtering and comparison only work on canonical values.

| Canonical | EN synonyms | ES synonyms |
|---|---|---|
| `pool` | pool, swimming pool, infinity pool | alberca, piscina |
| `gym` | gym, fitness center | gimnasio |
| `spa` | spa | spa |
| `rooftop` | rooftop, roof terrace | azotea, terraza |
| `beach_club` | beach club | beach club, club de playa |
| `parking` | parking, garage | estacionamiento, parking |
| `security` | security, gated | seguridad, vigilancia |
| `elevator` | elevator, lift | elevador |
| `jacuzzi` | jacuzzi, hot tub | jacuzzi |
| `yoga` | yoga | yoga |
| `restaurant` | restaurant, bar | restaurante, bar |

**Rule:** store only canonical values. Unknown amenities are dropped (or kept in a
separate `amenities_raw` list for reference, never used for filtering).

---

## 2. Currency — store original, convert at query time

- **Store:** `price_min_orig`, `price_max_orig`, `currency_orig` — exactly as the
  brochure states.
- **Default currency:** **MXN**.
- **Fallback:** **USD** only when no MXN price list is available.
- **Convert:** at query/compare time using the **current** `exchange_rates.json`.
- **Never** store a static converted price (it goes stale).

**Display:** show both when useful — `2,000,000 MXN (~$105k USD)`.

---

## 3. Delivery — parse + derive status

Raw values are messy: `may-2026`, `Inmediata`, `dic-2025`, `jun-2027`.

**Parse to:**
- `delivery_date` — ISO date (`2026-05-01`) when a date is present.
- `delivery_status` — derived against "today":
  - `ready` — "Inmediata" / "now" / date in the past.
  - `under_construction` — date in the future.
  - `pre_sale` — no date, or explicitly pre-sale.

**Freshness:** recompute `delivery_status` on every scan (dates drift, phases change).

---

## 4. Location — capture as written, resolve to a canonical place

- Store the location exactly as the source states it (`developments.location`,
  `developments.zone`, `structured.region`). Those are observations; never
  rewrite them to make a filter look clean.
- Do **not** geocode from the text, and do not infer a city from a pin.
- Resolve the observation against the versioned place vocabulary in
  `mcp_server/places.py` and `mcp_server/places_vocabulary.json`: city, community,
  neighbourhood, street, with parent-scoped aliases (`Centro` in Tulum is not
  `Centro` in Playa del Carmen). The result is `payload["geography"]` and, when
  recorded, `development_place_assignments`.
- The resolver is deterministic and never invents a place. A street, the city
  itself, an ambiguous alias or an unknown value is reported as such
  (`street_value`, `city_value`, `ambiguous`, `unresolved`) so a reviewer sees
  the defect instead of a plausible guess. Adding a place is a reviewed change
  to the vocabulary, not a per-adapter special case.
- A model may later adjudicate the genuinely ambiguous cases, but it must
  choose from this vocabulary and cite the evidence; it does not belong in the
  resolver or in an adapter.

---

## 5. Price range — extraction rules

- Extract the **overall range or starting price** mentioned.
- One price → `from X`. Multiple → `min - max`.
- Keep the **original currency** (see §2).
- If none → `null` (never invent). A listing with no stated price publishes as
  **price on request**; the amount stays empty. A stated but unreadable or
  implausible amount is withheld and reviewed, not published.

---

## 6. Unit types — extraction rules

- Capture the unit configurations as written: `"1 Bedroom"`, `"Studio, 1 & 2 Bed"`,
  `"4-Bed Villas"`.
- Keep the string; bedroom-count filtering parses it (see `catalog._matches_bedrooms`).

**A range is scope, not conflict.** `size_m2_min/max` and `bedrooms_min/max`
describe a development range across unit types and layouts. A studio's 20 m² and
a one-bedroom's 38 m² are both true; never call that a conflict and never
collapse it to one unit's value. Each observation carries its unit type where the
source names one (`studio`, `1_bed`, `2_bed`, `penthouse`, `inventory`,
`development`), and `facts.normalize_conflicts` reports a `range` with its
scopes. Only a single-valued fact — currency, sale class — can conflict.

A difference across *proven* unit types is a compatible range. Two values for
the same unit, metric and date are a real conflict, even for sizes or bedrooms.
An unprovable scope is `scope_unknown` and is withheld, never guessed from a
filename. Do not majority-vote two brochures into one value.

---

## 7. Confidence — honest quality signal

- `0.9+` — clean, complete text.
- `0.5-0.8` — partial / OCR-garbled.
- `< 0.5` — mostly unreadable.
- Below `0.7` → markdown shows a "⚠️ data quality: partial" banner.

---

## 8. Freshness — timestamps

- Store the Drive file's **`modified_time`** on every document.
- Surface it to the LLM: *"price from brochure, updated 2026-07-20"*.
- It is also the **incremental-refresh trigger** (md5 + modifiedTime).

---

## 9. data_tier — provenance

- `basic` — from Drive brochure/price-list extraction.
- `enriched` — from the heavy `/REAIupdate` pipeline (Qdrant), *if present*.
- The LLM states the tier: *"from official brochure"* vs *"from our database"*.
