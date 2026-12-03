# Developer reputation: evidence, not judgement

Status: proposal. Nothing in this document has been published. The rules here are
implemented in `mcp/mcp_server/developer_reputation.py`, which refuses a finding
that breaks them, so the code and this text are meant to be read together.

This is written to be handed to a Mexican lawyer along with a list of concrete
questions, rather than to settle the law ourselves. The distinction it defends is
the one that travels across jurisdictions: **we report what a source says, we do
not assert our own conclusion about a company.**

## The problem

A buyer deciding on a pre-sale development wants to know whether the developer
finished previous projects, and whether anyone is suing them. A developer page
that answers only with the developer's own marketing copy is useless for that.

The obvious answer — read forums and summarise — produces exactly the material
most likely to cause damage we cannot defend: an unattributed assertion about a
named commercial entity, assembled by a model, published on a site with the
owner's name on it.

## The rule

> A finding is a report of a source. It carries a URL, a date, and a category.
> It never characterises the developer.

What that allows:

> On r/tulum (March 2026), two owners describe deposits paid on a project whose
> construction was paused. [link]

What it refuses, even when the source says it:

> This developer takes deposits and does not build.

The second is our claim about the company. If it is wrong, "Reddit said it" is
not a defence by itself: the publication of a damaging statement of fact is
generally the publisher's act.

## What the code refuses, and why

| Refused | Reason |
| --- | --- |
| No URL | A paraphrase with no source cannot be checked by the reader, the developer, or a court. A model that merges five threads into one sentence produces a claim with no single source. |
| No date | "Currently" never ages out. A dismissed case would sit on a page as though current. `as_of` decays honestly. |
| A character judgement (`scam`, `fraud`, `estafa`, `unreliable`, …) | Turns a report into an assertion. Refused rather than softened: rewriting moves the same claim into better prose. |
| A sentence whose subject is the company | "The developer …" makes the claim ours. The subject must be the source: "a court filing …", "two owners on …". |
| No established developer identity | Researching the wrong company, or two companies with one name, attaches an allegation to the wrong business — the worst available outcome. |
| Category outside the fixed list | "Reputation" is not checkable. "Delivery delay", "litigation", "insolvency" are. |

## Publication gate

Source strength is ordered, and the order decides the gate:

| Source kind | Strength | May publish without a person reading it |
| --- | --- | --- |
| `court_record` | 5 | yes — a public act with an identifiable reference |
| `regulatory_record` | 5 | yes |
| `news` | 4 | yes |
| `developer` | 3 | no |
| `forum` | 2 | no |
| `social` | 1 | no |

Everything below `news` is stored and shown to the owner, never published
automatically. An anonymous account alleging misconduct by a named company is the
single shape most likely to be both wrong and actionable.

Any adverse finding additionally requires a right of reply before it is shown. A
positive record does not, so publishing praise is not made as slow as publishing
an accusation.

## What we deliberately do not claim

**Delivery on time.** It is not computable from our data. 296 of 775 developments
carry a planned delivery date and there is no field for actual completion;
`delivery_status = ready` means "now selling", not "delivered when promised".
Any such figure would be our inference dressed as a measurement.

**The developer's own claims are attributed to them.** Years active, completed
projects, directors and locations come from the developer's CV. We publish them
as the developer's statement, sourced to the document, not as our finding. The CV
is a marketing document; a page that says "the developer states 30 years and 12
completed projects, per their 2026 CV" is accurate even if the claim is generous.

## Questions for a Mexican lawyer

1. For a statement published on a commercial website about a named *persona
   moral* (and its directors), what is the applicable standard: daño moral under
   the Código Civil Federal, or a constitutional right-of-reply claim, or both?
2. Does accurately reporting a publicly available court or administrative record,
   with a link and a date, carry any exposure if the proceeding was later
   dismissed or the company acquitted?
3. Is a right of reply legally required before publication, or only advisable?
   If required, what form — written notice, a deadline, a published statement?
4. Does identifying a developer by name in a negative context engage the
   Ley Federal de Protección de Datos Personales in Persona Posesión when the
   named party is an individual developer rather than a company?
5. For aggregated claims ("owners report delays"), does citing each underlying
   source separately change the analysis versus one summary sentence?
6. If a developer is based outside Mexico but sells here, which jurisdiction
   governs a claim by them against the site?

## Implementation notes

- Findings live in their own table, keyed by developer slug plus source URL, so a
  re-run never duplicates a finding and a removed source can be retired.
- `validate()` is called on write, not on render, so a bad finding cannot enter
  the store and cannot be rescued by a later code path.
- `is_publishable()` is called at render, so a change in policy applies to stored
  findings without re-running research.
- Research is a separate, slow pass per developer, never part of a listing sync.
