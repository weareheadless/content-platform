# HubSpot newsletter drafts

Turns what the Wix pipeline already publishes into a HubSpot marketing email
draft in Susi's voice. It never sends, schedules, or publishes, and never writes
to the master template.

```bash
cd /MCP
PYTHONPATH=/srv/content-platform:/MCP /REAIupdate/reai-venv/bin/python \
  -m mcp_server.hubspot_newsletter create --options 2
```

`--options N` composes N independent drafts for the same issue — different
theme, different picks, separate `newsletter_id`s — so a human can read both and
send the better one. The weekly cron runs `scripts/weekly_newsletter.sh`
(Mondays 09:00), which is exactly that command. It never sends.

Output:

```json
{
  "newsletter_id": "newsletter-2026-11-04",
  "hubspot_email_id": "226513782550",
  "status": "DRAFT",
  "verification_passed": true,
  "created": true,
  "editor_url": "https://app.hubspot.com/email/21881116/edit/226513782550/content"
}
```

## Where the content comes from

| Part | Source |
|---|---|
| Listings | `developments` joined to `wix_links` (only live Wix pages) with a `wix_media_cache` image |
| Listing text | The copy already published on that listing's Wix page (`wix_content_cache.intro_html`) |
| Listing price | `developments.price_range`, else the lowest `price_observations.price_total` |
| Articles | Wix Blog `v3/posts/query`, English only, newest first, 180-day window |
| Market conditions | `reaiupdate` city research (market thesis, state, headwinds, tailwinds, regulatory outlook) + recent registered reporting |
| Inventory shape | Counts of what she actually represents, by city and property type |
| Subject, headline, intro, body, notes, CTA line | The copy model (`HUBSPOT_NEWSLETTER_COPY_MODEL`, default `z-ai/glm-5.3-flash`) |

`developments.summary` is deliberately never used: that column holds operator
notes and price provenance ("user confirmed", "supersedes the extracted
figure"), which must not reach a subscriber.

One editorial pass does the planning and the writing. The model receives the full
text of every candidate article, the real facts of every candidate listing, and
the week's regional reporting as background. It finds the theme, chooses the
items that carry it, and writes the issue — intro, article note, bridge,
listing note, CTA line, subject and preview. Nothing in the code picks items by
rule, forces a city match, or fills slots to capacity; an issue with one article
and no property is valid.

The article note is written from the article's actual text, not its excerpt.
The bridge is the paragraph that connects the argument to the property, which is
the reason the pairing exists at all. Research is guidance for the editor only:
it never appears in the email.

Code-side checks are structural only — the refs must exist in the dossier, the
JSON must parse, required fields must be non-empty, and the saved email is read
back and compared field by field.

Previously featured IDs are excluded indefinitely by default
(`HUBSPOT_NEWSLETTER_REUSE_WINDOW=0`). Run with
`PYTHONPATH=/srv/content-platform:/MCP` for the shared research adapter.
Concurrent different issue IDs are not yet protected by cross-issue content
reservations; run one newsletter composition at a time.

Website styling comes from `weareheadless/susimacdonald-rentals`
(`wix/embeds/home-featured-properties.html`, `home-about.html`, fetched
2026-11-04): Georgia headings, Arial body, warm off-white paper, forest ink,
pale-gold CTAs. Every issue ends with the standing call to action, a booking
link to `book-a-free-consultation-with-susi`.

## Configuration

Set in `/MCP/.env` (gitignored):

```bash
HUBSPOT_ACCESS_TOKEN=pat-...
HUBSPOT_PORTAL_ID=21881116
HUBSPOT_MASTER_EMAIL_ID=226529099944
HUBSPOT_API_BASE_URL=https://api.hubapi.com/marketing/emails/2026-09
HUBSPOT_NEWSLETTER_COPY_PROVIDER=openrouter
HUBSPOT_NEWSLETTER_COPY_MODEL=z-ai/glm-5.3-flash
HUBSPOT_NEWSLETTER_LISTING_SLOTS=4
HUBSPOT_NEWSLETTER_ARTICLE_SLOTS=3
HUBSPOT_NEWSLETTER_REUSE_WINDOW=0
```

The private app needs marketing email read and write scopes on portal 21881116.

## Tests

```bash
cd /MCP && PYTHONPATH=/MCP:/MCP/tests python -m unittest discover -s tests -p 'test_hubspot_newsletter.py'
```

33 tests, no network: the client is faked and the fixture is a sanitized
snapshot of the real master template.

## Verified against the live portal

- Clone, read, update, archive all work on the private app token.
- A real draft was created, populated, read back, and verified.
- The master template is unchanged after draft creation.
- A rerun does not create a second draft.
- The template is drag-and-drop (`@hubspot/email/dnd/announcement_2.html`) and
  every mapped widget is a standard `@hubspot/*` module. This is not proof of
  editor editability; manual acceptance is still required.

## Still needs a human

- **Open a generated draft in the HubSpot editor** and confirm the slots drag,
  edit, and preview correctly on desktop and mobile. API verification cannot
  prove editability.
- Drafts inherit `sendOnPublish: true` from the source newsletter, which is the
  normal state for a newsletter a human sends by hand. Publishing is never
  called from code, but anyone clicking publish in the HubSpot UI will send.
- Nothing is wired into the Operations UI or the job worker yet; this is the CLI
  and service layer only.
- The new topic-first selection and website-brand changes have unit tests;
  the existing live draft predates these changes and has not been overwritten.
  Short-layout rendering and drag-and-drop editability remain unverified.
