# Developer research collector — draft for the owner

Status: draft, 2026-12-19. Nothing is built or run. It needs a place in the plan
and the owner's approval of sources and cost before any code or spend.

## Why

A listing should tell a buyer who builds it and what that developer has done
before. The catalog has the pieces but not the research:

| Part | State (2026-12-19) |
| --- | --- |
| Developer identity (`developer_entity`) | 156 developers. 175 of 776 developments are linked to one, all of them through a developer CV found in the folder. The other 601 have no developer link. |
| Developer CV reader (`developer_cv`) | 170 CV reads; every claim must quote the CV. |
| Reputation rules (`developer_reputation`, `docs/developer-reputation-evidence.md`) | Rules only: a finding cites a URL, a date and a category, never judges the company; forum and social findings need a person's release. |
| Collector | Not built. Nothing searches for findings, so there are 0. |

## Two parts, in this order

### 1. Link every development to its developer (mostly free)

Research on the wrong company is the worst outcome (`developer_reputation`), so
identity comes first.

- Sources already in hand: the developer named in the development's own documents
  (brochure, price list, CV; read by the existing extractor), the BrokerCenter
  row's developer column, and the Drive folder structure (a developer's folder
  holding several developments, see plan step 5).
- The AI reads these and names the developer with a quote; code checks the quote
  and keeps marketer and developer apart (`developer.explicit_developer_name`
  already does this).
- Two developments link to one developer only when the names match after
  normalisation or the AI cites a document that states it.
- Cost: no new reads. It uses readings the pipeline already has, plus one small
  call per development where the documents disagree.

### 2. Research each developer (paid, per developer)

Per developer, with its established legal or trade name and city:

1. **Search.** A fixed query set per category (delivery delays, construction
   defects, litigation, insolvency, regulatory/PROFECO, complaints, completed
   projects), in Spanish and English: about 10 searches.
2. **Fetch.** Open the top results (about 8 pages), keep their text and date.
3. **Draft.** The AI drafts findings only from fetched text, each with the URL,
   the page's date, a category and a verbatim quote.
4. **Verify (code).** The quote must appear in the fetched page; URL, date and
   category must be present; the judgement-word and assertion rules in
   `developer_reputation.validate` apply. A failing draft is dropped, not
   rewritten.
5. **Release.** Court, regulatory and news findings can be published; forum and
   social findings wait for a person (`PUBLISHABLE_WITHOUT_REVIEW`).
6. **Refresh.** Re-run per developer every 90 days, or when a new development by
   that developer appears; a finding keeps its date and never says "currently".

## Cost estimate

| Item | Per developer | 156 developers |
| --- | --- | --- |
| Model (DeepSeek, about 8 page reads + drafting) | about $0.03–0.06 | about $5–9 |
| Search API (about 10 queries) | depends on provider | to be chosen |
| Refresh every 90 days | same | same, 4 times a year |

Run first on 5 developers with known histories (a hand-checked reference, as for
prices) and score it before any wider run.

## Questions for the owner

1. Where in the plan: after step 6 (other documents), as proposed here?
2. Which search provider, and is a paid one acceptable?
3. Who releases forum/social findings?
4. Has the lawyer review in `docs/developer-reputation-evidence.md` happened?
