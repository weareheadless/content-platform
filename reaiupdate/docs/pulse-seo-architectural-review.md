# Pulse Page & News Pipeline — SEO Architectural Review

> **Date:** 2026-07-24  
> **Status:** Diagnosis & Strategy  
> **Author:** Master Architect Review
>
> **Scope:** This review covers the legacy `/REAIupdate` news/Qdrant pipeline
> and its Webflow history. It does not describe the new `/MCP` SQLite catalog.
> See [`../PIPELINES.md`](../PIPELINES.md) for the current workspace boundary.

---

## 1. Diagnosis: Why Your Traffic Collapsed

### The Smoking Gun: Scaled Content Abuse

You have **762+ individual `/property-news/{slug}` URLs** — each a standalone page with a thin, AI-generated Twitter-style card, a photo gallery, and a link to the property. Google's systems have almost certainly flagged this as **scaled content abuse** under their spam policies.

Here's the chain of events:

```
Auto-generated card → individual URL → indexed by Google → competes with your real property pages → Google sees hundreds of near-duplicate, low-value AI pages → site-wide quality signal drops → impressions collapse
```

### What Google's Own Words Confirm

From Google's official AI content guidance (Feb 2023, still active):

> "Using automation—including AI—to generate content with the **primary purpose of manipulating ranking** in search results is a violation of our spam policies."

From Google's May 2026 AI Optimization Guide:

> "Creating **non-commodity content** that's helpful, reliable, and people-first" is what succeeds. Commodity content (like "7 Tips for First-Time Homebuyers") adds little unique insight. Non-commodity content (like "Why We Waived the Inspection & Saved Money") provides **unique expert takes** that go beyond common knowledge.

Your current news pages are the definition of **commodity content** — Gemini summarizes a PDF, wraps it in an HTML card, and publishes it as a standalone page. The same AI could generate the same summary for any competitor. There's zero unique human insight.

### The Specific Problems

| Problem | Severity | Evidence |
|---|---|---|
| **762+ thin indexed URLs** | 🔴 Critical | Each news item gets its own URL at `/property-news/{slug}` |
| **Near-duplicate content** | 🔴 Critical | Same development, same category, different dates = near-identical pages (e.g., Studio34 ×2 on Jul 15) |
| **False information risk** | 🟠 High | Vision AI misidentifies images; you confirmed "vision AI isn't so accurate" |
| **Webflow 1000-item limit** | 🟠 High | Collection cap causes redirect issues when cleaning old items |
| **No E-E-A-T signals** | 🟠 High | No human byline, no editorial review, no expert perspective |
| **Competes with real pages** | 🟡 Medium | `/property-news/maia-construction-update` competes with `/property/maia-playa-del-carmen` |
| **Hashtag-stuffed copy** | 🟡 Medium | `#PlayaDelCarmen #PlayaDelCarmenRealEstate #RivieraMaya` on every page |

### Recent Google Updates That Hit You

Google has been steadily tightening the noose on AI-scaled content:

- **March 2024 Core Update** — targeted scaled content abuse, deindexed hundreds of sites
- **August 2024 Core Update** — continued the quality push, demoting thin-content sites
- **November 2024 Site Reputation Abuse policy update** — cracked down on third-party content published on host sites
- **May 2026 AI Optimization Guide** — explicitly warned against commodity content and scaled content abuse
- **Spam policies now explicitly apply to generative AI responses** (May 2026 update)

The cumulative effect: if your site looks like it's mass-producing AI content, Google's systems now have multiple layers of defense to demote it.

---

## 2. What to Keep (It's Not All Bad)

Your instinct is correct — the news **data pipeline** is valuable. It's the **presentation** that's toxic.

### ✅ KEEP: Homepage Market Ticker Widget

The `generate_market_tickerv2.py` output is genuinely useful. It's embedded on the homepage, shows real-time market activity, and doesn't create standalone URLs. This is **product functionality**, not content spam.

### ✅ KEEP: Per-Development News Section

Displaying recent updates on each property page (e.g., `/property/maia-playa-del-carmen` showing "Latest: Structure topped out Jul 23") is excellent SEO. It adds **freshness signals** to your most important pages — the property listings themselves. Google rewards pages that are actively maintained.

### ✅ KEEP: Weekly Brief / CIO Report

The `weekly_report_generator.py` output is your **strongest SEO asset** in this pipeline. It synthesizes multiple data points into a coherent narrative, adds financial analysis, and provides genuine market intelligence. This is the kind of "non-commodity content" Google's May 2026 guide explicitly calls for.

### ✅ KEEP: The News Processor Data Pipeline

`news_processor.py` does valuable work — it processes developer PDFs, extracts structured data about price changes, inventory updates, and construction progress. The data is gold. Just don't make each data point a standalone URL.

---

## 3. The Architectural Pivot: From "Feed" to "Intelligence"

### Core Principle

> **Stop treating each AI-generated card as a standalone page. Instead, aggregate them into curated, data-rich intelligence products that only a human (or AI + human review) could produce.**

### The New Pulse Page: A Market Intelligence Dashboard

Replace the current `/pulse` page (paginated list of cards) with a **real-time market intelligence dashboard** that aggregates and visualizes the news data:

```
┌─────────────────────────────────────────────────────┐
│  RIVIERA MAYA MARKET PULSE                          │
│  Market intelligence updated every 30 minutes       │
├──────────────┬──────────────┬───────────────────────┤
│  🔥 TRENDING │  📊 BY CITY  │  🏗️ CONSTRUCTION      │
│  Top moves   │  Tulum: 12   │  VELOCITY             │
│  this week   │  PDC: 18     │  5 projects topped    │
│              │  Cozumel: 5  │  out this month       │
├──────────────┴──────────────┴───────────────────────┤
│  📰 THIS WEEK'S ACTIVITY                            │
│  ┌─────────────────────────────────────────────┐    │
│  │ Jul 23 — Maia structure topped out          │    │
│  │ Jul 23 — Selva Real: only 5 lots remain     │    │
│  │ Jul 21 — Elementos Life: up to 5% discount  │    │
│  │ ... (aggregated, not every item)            │    │
│  └─────────────────────────────────────────────┘    │
│                                                     │
│  📈 PRICE MOVEMENT RADAR                            │
│  [Visual: bar chart of price changes this month]    │
│                                                     │
│  🏗️ CONSTRUCTION PROGRESS TRACKER                   │
│  [Visual: project timeline visualization]           │
└─────────────────────────────────────────────────────┘
```

This page would:
- Aggregate 762 items into **~15-20 meaningful data visualizations and summaries**
- Show **trends, not individual tweets**
- Be genuinely useful to investors (your target audience)
- Pass Google's "helpful, people-first content" test
- Be a single, powerful URL instead of 762 weak ones

### No Individual News URLs

The single most important change: **stop creating `/property-news/{slug}` pages**.

Instead:
1. **On each property page** (`/property/{dev-name}`): embed the 3-5 most recent updates as an inline section. This is already partially done via the "NEWS" tab on property pages.
2. **On the Pulse dashboard**: aggregate all activity into the intelligence view
3. **In the weekly brief**: synthesize into the CIO report

### URL Strategy

| Current | Proposed | Action |
|---|---|---|
| `/property-news/{slug}` (762 URLs) | Removed | `noindex` all existing, stop creating new ones |
| `/pulse` (paginated feed) | `/pulse` (intelligence dashboard) | Complete redesign |
| Property pages (no news) | Property pages with embedded updates | Enhance |
| `/weekly-brief` | Keep, enhance with more data viz | Improve |

---

## 4. Implementation Roadmap

### Phase 1: Damage Control (Week 1)

**Step 1: Stop the bleeding.**
- Modify `news_processor.py` to **stop creating Webflow CMS items** in the Marketing collection (or mark them `isDraft: true`)
- Continue processing files and logging to `news_alerts.jsonl` — don't lose the data pipeline
- Add `noindex` meta tag to all existing `/property-news/*` pages via Webflow custom code

**Step 2: Audit existing content.**
- Export all 762 CMS items from Webflow
- Identify duplicates (same dev + same category + close dates)
- Archive/delete all but the most recent per development per category

### Phase 2: Build the Intelligence Layer (Week 2-3)

**Step 3: Create `intelligence/pulse_dashboard.py`.**
- New script that reads from `news_alerts.jsonl` (or directly from Qdrant)
- Aggregates by: city, category, development, time period
- Generates:
  - Weekly activity summary (top 10 developments by activity)
  - Price change radar (which developments had price movements)
  - Construction velocity tracker (stage progression)
  - "Scarcity signals" (developments nearing sell-out)
- Outputs structured data + HTML to Webflow as a single CMS item (the Pulse page)

**Step 4: Enhance property pages with news.**
- Modify the SEO listing sync to pull recent news per development
- Embed 3-5 most recent updates in a collapsible section on each property page
- Include structured data (`NewsArticle` schema) for the updates

**Step 5: Add human review checkpoint.**
- Add a simple review queue in the admin app (`orchestrators/app.py`)
- Flag news items with confidence scores below threshold
- Allow one-click approve/reject/edit before publishing

### Phase 3: SEO Offensive (Week 3-4)

**Step 6: Build authority content around the data.**
- The weekly brief becomes the flagship SEO asset
- Add data visualizations (charts, trend lines, heatmaps)
- Add expert commentary (even if AI-assisted, reviewed by human)
- Target long-tail keywords: "Riviera Maya real estate market trends July 2026", "Playa del Carmen construction progress report", etc.

**Step 7: Structured data overhaul.**
- Pulse dashboard: `WebPage` + `CollectionPage` schema
- Weekly brief: `Article` + `NewsArticle` schema with author byline
- Property pages: enhanced `ApartmentComplex` + `Product` hybrid schema (already planned in price-table-refactor)

**Step 8: Internal linking strategy.**
- Pulse page links to relevant city pages and property pages
- Weekly brief links to mentioned properties
- Property pages link to Pulse for broader market context

---

## 5. Technical Changes to `news_processor.py`

### Option A: Minimal Change (Quick Win)

```python
# In publish_to_webflow_news(), change:
payload = {"isArchived": False, "isDraft": False, "fieldData": field_data}
# To:
payload = {"isArchived": False, "isDraft": True, "fieldData": field_data}
```

This keeps items in Webflow but prevents them from being published. Widgets that pull from the collection can still read drafts via the API.

### Option B: Bypass Webflow Entirely (Recommended)

Instead of creating Webflow CMS items, write news data directly to Qdrant and let the intelligence layer consume it:

```python
# New: store news in Qdrant instead of Webflow
def store_news_to_qdrant(qc, dev_name, category, summary, ...):
    qc.upsert(
        collection_name="development_events",
        points=[models.PointStruct(
            id=str(uuid.uuid4()),
            vector={"default": [0.0] * 1024},
            payload={
                "development_name": dev_name,
                "category": category,
                "summary": summary,
                "twitter_copy": twitter_copy,
                "image_urls": nginx_urls,
                "timestamp": datetime.now(timezone.utc).isoformat(),
                "city": city_name
            }
        )]
    )
```

This is cleaner, avoids the Webflow 1000-item limit entirely, and lets downstream consumers (widget, property pages, weekly brief, pulse dashboard) all read from a single source of truth.

---

## 6. Vision AI Accuracy — The Quality Problem

You flagged that Gemini Vision sometimes makes up false information. This is a real risk — Google's E-E-A-T framework heavily penalizes factual inaccuracies, especially in Your Money or Your Life (YMYL) categories like real estate.

### Mitigations

1. **Confidence gating**: Add a confidence score to the prompt output. If Gemini isn't confident, flag for human review.

2. **Structured cross-reference**: When Gemini extracts a price, check if it matches known price ranges for that development in Qdrant. Outliers → flag.

3. **Category validation**: "Promo" claims about discounts should be cross-referenced against known payment plans. False discounts are legally dangerous.

4. **Human-in-the-loop for public pages**: Items that will appear on property pages or the Pulse dashboard should be reviewed. Items that only feed the internal widget can be looser.

5. **Source attribution**: Always link back to the original PDF. If the AI got it wrong, the source document provides a fallback.

---

## 7. The Competitive Edge: What Nobody Else Has

The Riviera Maya real estate market has NO data-driven intelligence platform. Zillow doesn't operate here. The MLS (AMPI) is fragmented. Most agents post static listings on Facebook.

Your **unfair advantage** is the automated processing of developer PDFs. Nobody else is systematically extracting:
- Real-time inventory counts
- Price changes across developments
- Construction progress timelines
- Promotional offer tracking

The mistake was presenting this as a **Twitter feed**. The opportunity is presenting it as **institutional-grade market intelligence**.

### Inspiration: What Works in Other Markets

| Platform | What They Do | Applicable to Casamigo |
|---|---|---|
| **MarketWatch / Bloomberg** | Curated market dashboards with data viz, not raw feeds | ✅ Pulse dashboard |
| **Zillow** | Per-property price history charts | ✅ Price change radar |
| **Curbed / The Real Deal** | Weekly market roundups with expert commentary | ✅ Weekly brief |
| **AirDNA / Rabbu** | Data-driven investment analytics | ✅ Your "Alpha Pick" section already does this |
| **Glassdoor / Levels.fyi** | Crowd-sourced data presented as research | ✅ Aggregate trends from developer data |

---

## 8. Summary: The One-Page Decision

| Decision | Rationale |
|---|---|
| **Kill individual news URLs** | They're the SEO cancer. Noindex them immediately. |
| **Keep the data pipeline** | Processing PDFs and images is your moat. Don't lose it. |
| **Transform Pulse into a dashboard** | One powerful URL instead of 762 weak ones. |
| **Embed news on property pages** | Freshness signals where they matter most. |
| **Elevate the weekly brief** | Your best SEO asset — make it richer. |
| **Add human review for public content** | E-E-A-T demands it. Even a light review beats zero review. |
| **Store news in Qdrant, not Webflow CMS** | No 1000-item cap, cleaner architecture. |
| **Aggregate, don't duplicate** | Trends > tweets. Intelligence > information. |

---

## 9. Priority Action Items

| # | Action | Impact | Effort | Timeline |
|---|---|---|---|---|
| 1 | Noindex all `/property-news/*` pages | 🔴 Critical | Low | Day 1 |
| 2 | Stop publishing new CMS items as live | 🔴 Critical | Low | Day 1 |
| 3 | Archive duplicate/old news items in Webflow | 🟠 High | Medium | Week 1 |
| 4 | Build Pulse intelligence dashboard | 🟠 High | High | Week 2-3 |
| 5 | Enhance property pages with embedded news | 🟡 Medium | Medium | Week 2-3 |
| 6 | Add human review checkpoint to admin app | 🟡 Medium | Medium | Week 3 |
| 7 | Add structured data to weekly brief | 🟡 Medium | Low | Week 3 |
| 8 | Migrate news storage from Webflow to Qdrant | 🟢 Nice-to-have | Medium | Week 4 |

---

*This review is based on analysis of the live casamigo.net Pulse page, the full `news_processor.py` codebase (v7.1, ~950 lines), Google's official AI content and spam policy documentation, and the latest Google Search Central guidance (through July 2026).*
