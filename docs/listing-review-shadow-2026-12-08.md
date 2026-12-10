# Listing review shadow run — 2026-12-08

Status: read-only shadow run. No decision was stored, no listing was published.
The sample is 8 developments chosen to cover known failure modes, not a
statistically representative sample of the 294 published listings.

Read with [`listing-pipeline-production-plan.md`](listing-pipeline-production-plan.md)
(WP2) and [`pipeline-audit-2026-12-08.md`](pipeline-audit-2026-12-08.md).

## What was run

- `mcp_server.listing_review.review_listing(slug)` with `apply=False`.
- Model: `deepseek/deepseek-v4.1-flash` on the host chain, 32,000-token
  budget with a 48,000 retry. The first exploratory pass used
  `openai/gpt-4.1-mini`; the owner fixed the model choice to DeepSeek, the
  sample was re-run, and the catalogue-wide run uses DeepSeek only.
- Prompt: `listing-review-prompt-1`; contract: `listing-review-1`.
- Each answer passed the same validation a stored decision would.

| Listing | Why it was chosen | Decision | What the reviewer did |
| --- | --- | --- | --- |
| `maia` | range across unit types read as four conflicts; planned delivery in the past | `approve_with_omissions` (later `approve`) | first run resolved size to 20–35 m² and bedrooms to 1; after the scope fix it approves with 20–38 m² and 0–2 bedrooms and no correction |
| `kolmena` | description is a photo caption; delivery past | `approve_with_omissions` | corrected the area maximum to 161.13 m² with a quote; omitted delivery |
| `club-aqua` | implausible price; unresolved zone; bedroom conflict | `approve_with_omissions` | omitted the 150,000 MXN price and the unresolved `Marina` zone; corrected bedrooms 1–3 and sizes 77–150 m² from the Memoria |
| `aldea-kalan` | city used as region; bedroom conflict | `approve_with_omissions` | omitted both bedroom bounds as unresolved; kept the rest |
| `tringulo` | `images_required`, no usable gallery | `approve_with_omissions` | omitted the gallery and requested at least 5 usable images |
| `kalani-25` | zone/region conflict; images gate | `approve_with_omissions` | omitted the conflicting neighbourhood; requested images |
| `aldea-muk` | no price, no description | `needs_evidence` | omitted price and description; requested both |
| `siwa-elev` | implausible price; four conflicting size figures | `approve_with_omissions` | withheld the price and the three size fields; requested a consolidated size/price document |

Final run: 8 valid decisions out of 8. One (`kolmena`) needed a single bounded
repair attempt after the first answer used `...` in quotes and claimed an
omission it did not make.

### Correction after the run: a range is not a conflict

`maia` was the wake-up call. Its four recorded "conflicts" were not
disagreements: the brochure reports the development range, `Suite-Hotelera.png`
is a 20 m² studio, `1-Bedroom-B/D.png` are 36–38 m² one-bedrooms, and the
inventory is a single unit. The reviewer had "resolved" them by majority and
collapsed the development to 1 bedroom — a wrong correction produced by a wrong
label.

Typed facts now carry the scope (studio, 1-bed, 2-bed, inventory, development)
and treat size/bedroom fields as a `range` across units, not a `conflict`.
Only a single-valued fact (currency, sale class) with two values is a conflict.
On the 294 published listings this changed the count from 318 "conflicts" to
**318 ranges and 0 conflicts**; `maia` re-run approves with no correction,
keeping 20–38 m² and 0–2 bedrooms.

The lesson is the one this report already argued: the reviewer's job is to read
the documents, not to flatten a legitimate range. The decision that remains is
how to scope an observation, not how to pick a winner.

## What the run proved

The validator is doing real work. Across the failed intermediate attempts it
caught, and the reviewer then fixed:

- fabricated or paraphrased quotes (`size_m2_range 48.62-289.44`);
- quotes joined with `...` across two passages;
- short quotes that prove nothing (`20 m2`);
- evidence attributed to a packet section (`GEOGRAPHY`, `TYPED FACTS`,
  `OPEN GATES`) instead of a document;
- several documents joined into one evidence reference;
- `approve_with_omissions` with no omission;
- a missing top-level `decision`;
- `evidence_requests` returned as one string, which the validator had been
  splitting into characters (fixed);
- a `correct` action carrying a null value instead of an omission (fixed).

The validator also now matches file names across accents, punctuation and
extension, and compares quotes ignoring typography, while still requiring the
words in order.

## Catalogue-wide shadow (2026-12-08)

The full published population was reviewed read-only with the host chain
(`deepseek/deepseek-v4.1-flash`) at a 32,000-token budget and a 48,000 retry,
the same policy as the writer:

- 294 published listings; 288 valid decisions, 6 provider failures
  (`alto-mare`, `cardinal-tulum`, `cosmos-by-amari`, `erena`, `meek`,
  `sunrise-residences`).
- Decisions: 82 `approve`, 179 `approve_with_omissions`, 27 `needs_evidence`.
- The policy changes worked: `aldea-muk` now approves as price on request, and
  `tringulo`/`kalani-25` return `needs_evidence` for fewer than five images.
- 288 decisions are stored in `listing_review_decisions`; 107 readings were
  written for 64 developments.
- 12 proposed size/bedroom readings would narrow a development range; they were
  not written. Each is an open `fact_reading_narrowing` review case.
- `scripts/fact_readings_diff.py`: 33 published fields across 24 listings would
  change. The diff is the review artifact; no consumer has been republished.

The six provider failures are retryable, not refusals.

## What the run found that needs a decision

1. **The host model cannot run the reviewer as-is.** `deepseek-v4.1-flash`
   spends the whole output budget on reasoning for a 50k-character prompt: with
   `max_tokens` 4,000, 8,000 and 16,000 it returned empty content and
   `finish_reason=length`. A direct-answer model is required. `MCP_REVIEW_MODEL`
   / `MCP_REVIEW_PROVIDER` implement that, and `mcp_jobs` now sets them.
2. **`maia` bedrooms.** The reviewer chose 1–1 bedrooms from a single inventory
   row; the development has 0–2 bedrooms across studio, one- and two-bedroom
   units. This is the scope error corrected above, and the reason a range is
   never a "conflict" to resolve.
3. **`kolmena` area maximum.** 161.13 m² is supported by the price list; the
   recorded 289.44 m² came from another table. The reviewer's correction is
   plausible and needs a source-level check.
4. **`tringulo` without a gallery.** It approved with the gallery omitted. If
   the page is not viable without images, WP3's viability policy must refuse
   that omission rather than treat it as publishable.
5. **`aldea-muk` price on request.** It returned `needs_evidence` because both
   price and description were missing. Under the corrected policy a missing
   price alone should yield a price-on-request listing; the reviewer should omit
   the price and approve when the rest is strong enough. The prompt says so for
   `price_review`; it does not yet say it for an absent price.
6. **`siwa-elev` price.** The reviewer withheld the 282,240 MXN price on a
   `price_review` gate, which is the intended behaviour. WP3 still has to apply
   that omission consistently across consumers.

## Decisions (owner, 2026-12-08)

- **Five usable images are required.** A listing with fewer does not publish;
  the reviewer returns `needs_evidence`, and `images_required` cannot be cleared
  by omitting the gallery.
- **Price on request is publishable.** No stated price is a warning, not a
  blocker; the listing publishes with the amount withheld. A stated but
  unreadable or implausible amount still blocks.
- **The reviewer and writer stay on the host reasoning model.** The reviewer
  gets 32,000 tokens with a 48,000 retry; the writer gets 16,000 with a 32,000
  retry. The writer was verified on `studio34`, `dk-42`, `paravian` and
  `nativo-sunset`, which had been failing at 8,000 (56–78 s each).

## Before the catalogue-wide shadow run

- human-sample every high-impact identity/currency/mapping proposal;
- confirm the scope classifier on a stratified sample of unit-type documents,
  not just `maia`;
- store the accepted corrections as `fact_readings` and inspect
  `scripts/fact_readings_diff.py` before any republish;
- run the same 8 listings again with a stored decision to prove idempotence;
- then run the 294 in shadow, diff against the current values, and sample.
