# -*- coding: utf-8 -*-
"""
MCP Catalog — central configuration.

All paths are relative to the /MCP root so the whole system is self-contained
and independent from /REAIupdate (the website pipeline). The only read-only
inputs from REAIupdate are the BaseTotal snapshot and the dev_data/*.json
seed files.
"""
import os
from pathlib import Path

from dotenv import load_dotenv

# Load .env from /REAIupdate (shared secrets: OpenRouter, Drive, Brevo).
load_dotenv(Path(os.getenv("REAI_ROOT", "/REAIupdate")) / ".env")
# Also load a local /MCP/.env if present (MCP-specific overrides).
# override=True so MCP's own .env can replace shared values (e.g. a dedicated
# OpenRouter key) instead of being silently ignored by python-dotenv's default
# no-override behaviour.
load_dotenv(Path(__file__).resolve().parent.parent / ".env", override=True)

# ── Root ────────────────────────────────────────────────────────────────────
MCP_ROOT = Path(os.getenv("MCP_ROOT", "/MCP"))

# ── Data & storage ─────────────────────────────────────────────────────────
DATA_DIR = Path(os.getenv("MCP_DATA_DIR", MCP_ROOT / "data"))
STORAGE_DIR = Path(os.getenv("MCP_STORAGE_DIR", MCP_ROOT / "storage"))
LOGS_DIR = Path(os.getenv("MCP_LOGS_DIR", MCP_ROOT / "logs"))

CATALOG_DB = DATA_DIR / "mcp_catalog.db"
LEADS_DB = DATA_DIR / "mcp_leads.db"
CRAWL_STATE_FILE = DATA_DIR / "crawl_state.json"
SEED_INDEX_FILE = DATA_DIR / "seed_index.json"

# Per-development storage layout:
#   storage/{dev_slug}/docs/{doc_type}/{file_id}.pdf
#   storage/{dev_slug}/images/{file_id}.jpg
#   storage/{dev_slug}/text/{file_id}.txt
DOCS_DIR_NAME = "docs"
IMAGES_DIR_NAME = "images"
TEXT_DIR_NAME = "text"
VIDEOS_DIR_NAME = "videos"

# ── Read-only seeds from the website pipeline ──────────────────────────────
REAI_ROOT = Path(os.getenv("REAI_ROOT", "/REAIupdate"))
BASETOTAL_SNAPSHOT = Path(os.getenv("BASETOTAL_SNAPSHOT", REAI_ROOT / "data" / "basetotal_snapshot.json"))
DEV_DATA_DIR = Path(os.getenv("DEV_DATA_DIR", REAI_ROOT / "dev_data"))
# Shared exchange rate cache (USD base: MXN, CAD, EUR).
EXCHANGE_RATES_FILE = Path(os.getenv("EXCHANGE_RATES_FILE", REAI_ROOT / "data" / "exchange_rates.json"))

# A price list older than this keeps its amounts but carries the dated notice
# ("Prices as of <date>; may have changed" / "Precios a <fecha>; pueden haber
# cambiado"). It is the same 90-day threshold the availability snapshot path
# uses (`read_write_check.AVAILABILITY_STALE_DAYS`); it is policy, not shell
# configuration, so it is not read from the environment.
PRICE_SQM_STALE_DAYS = 90

# ── Google Drive ───────────────────────────────────────────────────────────
# OAuth token.json (user delegation) can access public "Anyone with the link"
# folders — the service account alone cannot. Prefer token.json, fall back to
# the service account, then to public direct-download URLs.
DRIVE_TOKEN_FILE = Path(os.getenv("DRIVE_TOKEN_FILE", REAI_ROOT / "token.json"))
SERVICE_ACCOUNT_FILE = Path(os.getenv("GOOGLE_APPLICATION_CREDENTIALS", REAI_ROOT / "service-account.json"))
DRIVE_SCOPES = ["https://www.googleapis.com/auth/drive.readonly"]

# ── Crawl behaviour ────────────────────────────────────────────────────────
# Validation mode: only crawl the first N developments (ordered by snapshot).
# Set to 0 to crawl everything.
CRAWL_LIMIT = int(os.getenv("MCP_CRAWL_LIMIT", "5"))
# Minimum file size to consider (bytes) — skips tiny junk files.
MIN_FILE_SIZE_BYTES = int(os.getenv("MCP_MIN_FILE_SIZE", "10240"))
# Maximum file size to download (bytes) — skips huge videos/archives.
MAX_FILE_SIZE_BYTES = int(os.getenv("MCP_MAX_FILE_SIZE", str(50 * 1024 * 1024)))
# Seconds to sleep between Drive API calls (rate-limit politeness).
DRIVE_API_DELAY = float(os.getenv("MCP_DRIVE_API_DELAY", "0.25"))
# Seconds to sleep between file downloads.
DOWNLOAD_DELAY = float(os.getenv("MCP_DOWNLOAD_DELAY", "0.5"))
# Retry count for downloads.
DOWNLOAD_RETRIES = int(os.getenv("MCP_DOWNLOAD_RETRIES", "3"))

# ── Document classification ────────────────────────────────────────────────
# Doc types aligned with the dev_data/*.json schema (10 types) + other.
DOC_TYPES = [
    "brochure",
    "price_list",
    "availability_map",
    "financing_plan",
    "developer_profile",
    "technical_specs",
    "finishes_list",
    "master_plan",
    "video_tour",
    "promo",
    "other",
]

# ── LLM (cheap text extraction) ────────────────────────────────────────────
LLM_TEXT_MODEL = os.getenv("MCP_LLM_TEXT_MODEL", "deepseek/deepseek-v4.1-flash-1017")
# Output token budget for the text LLM (structured extraction). The code
# retries with 2x/4x this budget on finish_reason='length', so this is the
# floor, not a hard cap. 2000 is the proven value for fact-dense summaries.
LLM_MAX_TOKENS = int(os.getenv("MCP_LLM_MAX_TOKENS", "2000"))
# Max input chars sent to the text LLM. long/garbled OCR text burns the
# model's token budget on reasoning (finish_reason='length', empty output),
# which made extractions get rejected. We keep the doc prefix PLUS windows
# around amenity keywords instead of the whole document.
LLM_MAX_INPUT_CHARS = int(os.getenv("MCP_LLM_MAX_INPUT_CHARS", "4000"))
# Disable chain-of-thought (thinking) for the text model. DeepSeek-V4.1-Flash
# is a reasoning model that spends its entire output budget on
# reasoning_content BEFORE emitting the JSON answer. On long/table-heavy
# price lists this caused finish='length' with empty content, slow responses
# that hit the API gateway's timeout (504), and wasted reasoning tokens. With
# thinking=disabled the model returns the JSON directly (~25x faster, ~0
# reasoning tokens = big cost saving).
TEXT_DISABLE_THINKING = os.getenv("MCP_TEXT_DISABLE_THINKING", "true").lower() == "true"

# ── API providers ──────────────────────────────────────────────────────────
# Every model call (text, vision, OCR, captions, copy) goes through one chain:
# `/SOCIAL/configs/llm.env` via `llm_chain` — commandcode, then openrouter, then
# opencode, each on DeepSeek V4.1 Flash, first provider with credit answers.
# Entrim is gone (out of credits since 2026-12-03, and a single vendor per call
# type is what let it stop every read silently). There is no per-purpose
# provider or model to configure here any more.
from .llm_chain import available as _llm_chain_available

LLM_CHAIN = "llm.env"
# Kept for the callers that check "is a model configured?" before calling. They
# hold a marker, not a key: the keys are read from llm.env at call time.
TEXT_API_KEY = VISION_API_KEY = LLM_CHAIN if _llm_chain_available() else ""
TEXT_BASE_URL = VISION_BASE_URL = None
TEXT_MODEL_ACTUAL = "deepseek-v4.1-flash (llm.env chain)"

# OpenRouter stays only for non-model integrations that still read it directly.
OPENROUTER_API_KEY = os.getenv("OPENROUTER_API_KEY", "")
OPENROUTER_BASE_URL = "https://openrouter.ai/api/v1"

# Google Gemini is reserved for the small, grounded web-search pass used by
# the investment brief (search grounding is not something the chain offers).
GEMINI_SEARCH_MODEL = os.getenv("MCP_GEMINI_SEARCH_MODEL", "gemini-2.5-flash")

# ── OCR / text extraction ──────────────────────────────────────────────────
# OCR engine: "zerox" (OpenRouter vision model) or "none".
OCR_ENGINE = os.getenv("MCP_OCR_ENGINE", "zerox")
# Vision model used by Zerox OCR (OpenRouter: qwen/qwen3.7-plus; Entrim: Qwen/Qwen3.8-27B).
OCR_VISION_MODEL = None  # the llm.env chain decides
# DPI for rendering PDF pages before OCR (higher = better tables, more tokens).
OCR_DPI = int(os.getenv("MCP_OCR_DPI", "300"))
# Max pages to OCR per document (cost control).
OCR_MAX_PAGES = int(os.getenv("MCP_OCR_MAX_PAGES", "8"))
# Max tokens for OCR transcription (normal docs). Price lists get a higher
# budget (OCR_PRICELIST_MAX_TOKENS) since they contain dense tables that need
# more tokens to transcribe as markdown tables without truncation.
OCR_MAX_TOKENS = int(os.getenv("MCP_OCR_MAX_TOKENS", "2048"))
# Higher token budget for price-list OCR pages (table-heavy, needs room to
# output full markdown rows without hitting max_tokens).
OCR_PRICELIST_MAX_TOKENS = int(os.getenv("MCP_OCR_PRICELIST_MAX_TOKENS", "4096"))
# Max pages to extract text from via PyMuPDF (free path).
TEXT_MAX_PAGES = int(os.getenv("MCP_TEXT_MAX_PAGES", "20"))
# Minimum extracted text length (chars) below which OCR kicks in.
# Raised to 1000: many brochures have a thin text layer (Issuu links, titles)
# but the real content (amenities, descriptions) is in images. Below this
# threshold we OCR with the vision model (qwen) to capture the image content.
TEXT_MIN_CHARS = int(os.getenv("MCP_TEXT_MIN_CHARS", "1000"))
# Hard wall-clock budget for a single ask_vision() crawl (seconds). The vision
# fallback used to cascade 5 pages x 3 retries x 240s timeouts — up to 60 min
# per price list. This bounds the whole crawl so a slow provider can never
# stall a simple "what's the price?" question. 300s (5 min) is a wide ceiling
# that still lets the model answer without turning a price lookup into a
# 30-minute run.
VISION_TIME_BUDGET_SECONDS = float(os.getenv("MCP_VISION_TIME_BUDGET_SECONDS", "300"))

# ── Compression ────────────────────────────────────────────────────────────
# Compress PDFs with Ghostscript if the compressed size is < this fraction of
# the original (otherwise keep the original — already optimized).
COMPRESS_RATIO = float(os.getenv("MCP_COMPRESS_RATIO", "0.9"))
# Ghostscript PDF settings: /ebook (~150dpi) is a good quality/size tradeoff.
GS_PDF_SETTINGS = os.getenv("MCP_GS_PDF_SETTINGS", "/ebook")
# Convert images to webp if the webp is < this fraction of the original size.
IMAGE_COMPRESS_RATIO = float(os.getenv("MCP_IMAGE_COMPRESS_RATIO", "0.9"))
# Max dimension (px) for the longest side of stored images (gallery quality).
IMAGE_MAX_DIM = int(os.getenv("MCP_IMAGE_MAX_DIM", "1600"))
# WebP quality (0-100).
IMAGE_WEBP_QUALITY = int(os.getenv("MCP_IMAGE_WEBP_QUALITY", "80"))

# ── Per-development download budget ────────────────────────────────────────
# Hard cap on total files downloaded per development. Prevents the crawler
# from pulling thousands of raw photos / unclassified PDFs from large Drive
# folders. The key documents (brochure, price list, availability, financing)
# are always prioritized; "other" docs and gallery images fill the remaining
# budget.
MAX_FILES_PER_DEV = int(os.getenv("MCP_MAX_FILES_PER_DEV", "20"))
# Max gallery images per development (subset of MAX_FILES_PER_DEV).
MAX_IMAGES_PER_DEV = int(os.getenv("MCP_MAX_IMAGES_PER_DEV", "12"))
# Keep enough source photos for the public gallery and Wix's separate lower
# gallery placement; intake can still use a smaller general-purpose image cap.
LISTING_GALLERY_IMAGE_LIMIT = int(os.getenv("MCP_LISTING_GALLERY_IMAGE_LIMIT", "30"))
# Max "other" (unclassified) documents per development (subset of budget).
MAX_OTHER_DOCS_PER_DEV = int(os.getenv("MCP_MAX_OTHER_DOCS_PER_DEV", "3"))
# Max documents of each key type per development (e.g. 2 brochures, 2 price
# lists). Prevents grabbing every brochure variant from a large folder.
MAX_DOCS_PER_TYPE = int(os.getenv("MCP_MAX_DOCS_PER_TYPE", "2"))
# If a Drive folder listing returns fewer than this many files, re-list once
# to rule out a transient listing failure (which can return a tiny subset).
MIN_FILES_RETRY_THRESHOLD = int(os.getenv("MCP_MIN_FILES_RETRY_THRESHOLD", "5"))
# Max sample files to list per folder in the structure tree (so the LLM sees
# what's in each folder without listing thousands of files).
TREE_SAMPLE_FILES = int(os.getenv("MCP_TREE_SAMPLE_FILES", "5"))

# ── Image captioning ───────────────────────────────────────────────────────
# Caption gallery images with the vision model so the LLM can describe what
# each photo shows (e.g. "master bedroom", "rooftop pool"). Uses the same
# vision model as Zerox OCR.
IMAGE_CAPTION_ENABLED = os.getenv("MCP_IMAGE_CAPTION_ENABLED", "true").lower() == "true"
# Max gallery images to caption per development (cost control).
IMAGE_CAPTION_MAX = int(os.getenv("MCP_IMAGE_CAPTION_MAX", "8"))
# Output token budget for caption/classify calls. The Entrim vision model
# (Qwen3.8-27B) is a reasoning model that burns its output budget on
# chain-of-thought BEFORE emitting the JSON — with a small budget (200-2000)
# it hits finish='length' with EMPTY content (this is why captions were
# silently broken before). 8000 gives it room to reason AND return the JSON,
# and leaves margin for larger/denser image prompts (reasoning tokens scale
# with input size). caption_image/classify_image escalate 2x on
# finish='length' as a safety net.
IMAGE_CAPTION_MAX_TOKENS = int(os.getenv("MCP_IMAGE_CAPTION_MAX_TOKENS", "8000"))
# Vision model used for captioning (same as OCR).
IMAGE_CAPTION_MODEL = None  # the llm.env chain decides
# Model for calls that carry images (gateway route id, e.g.
# custom-opencode-go/qwen3.8-flash). Unset: images go through the text chain.
# Set: image calls go only to the provider that serves that route.
VISION_CHAIN_MODEL = os.getenv("MCP_VISION_MODEL") or None

# Max PDF pages the full-document vision extractor renders for the model.
# Many project brochures are long decks (20-30+ pages) where the real content
# (reception, landscaping, design details) sits on later pages. Previously
# fixed at 3, so the model only ever saw the cover + first pages and returned
# sparse descriptions. Rendering the whole deck (at a lower DPI to keep the
# input cheap) lets the vision model capture the full project.
VISION_FULLDOC_MAX_PAGES = int(os.getenv("MCP_VISION_FULLDOC_MAX_PAGES", "40"))
# DPI used for the full-doc vision render. Lower than OCR/standard because we
# send many pages at once; the model reads for content, not fine tables.
VISION_FULLDOC_DPI = int(os.getenv("MCP_VISION_FULLDOC_DPI", "110"))
# Max contact-sheet images to send in a single vision call. The vision provider
# caps at 4 images per prompt, so longer brochures are batched: first batch with
# the full prompt, later batches with an "additional pages" prompt, results are
# merged (amenities union, best non-empty fields, highest confidence).
VISION_FULLDOC_IMAGES_PER_CALL = int(os.getenv("MCP_VISION_FULLDOC_IMAGES_PER_CALL", "4"))

# ── Leads ──────────────────────────────────────────────────────────────────
LEAD_EMAIL_ENABLED = os.getenv("MCP_LEAD_EMAIL_ENABLED", "false").lower() == "true"
LEAD_EMAIL_RECIPIENTS = os.getenv("MCP_LEAD_EMAIL_RECIPIENTS", "")  # comma-separated
LEAD_EMAIL_DEDUP_DAYS = int(os.getenv("MCP_LEAD_EMAIL_DEDUP_DAYS", "7"))
# Reject dummy emails (case-insensitive substring match).
DUMMY_EMAIL_PATTERNS = ["test@", "example.com", "your@email", "user@", "foo@", "bar@", "@test"]

# ── SQLite / DB ─────────────────────────────────────────────────────────────
# Connection timeout & busy-wait for cross-process writes (WAL). Prevents
# 'database is locked' failures when the scanner and a backfill/script write
# concurrently. Milliseconds.
DB_BUSY_TIMEOUT_MS = int(os.getenv("MCP_DB_BUSY_TIMEOUT_MS", "30000"))
# Auto-checkpoint every N WAL pages (~4KB each). Bounds WAL growth so committed
# frames are written to the main DB regularly instead of accumulating.
DB_WAL_AUTOCHECKPOINT_PAGES = int(os.getenv("MCP_DB_WAL_AUTOCHECKPOINT_PAGES", "1000"))

# ── MCP server ─────────────────────────────────────────────────────────────
MCP_SERVER_NAME = "casamigo-mcp"
MCP_SERVER_VERSION = "0.1.0"
# Public base URL for served documents (nginx). Empty = local file paths only.
PUBLIC_BASE_URL = os.getenv("MCP_PUBLIC_BASE_URL", "https://static.casamigo.net/mcp")
# Expiry (seconds) for signed document links.
LINK_TTL_SECONDS = int(os.getenv("MCP_LINK_TTL", str(24 * 3600)))
# HMAC secret for signed links. MUST be set in production.
LINK_SECRET = os.getenv("MCP_LINK_SECRET", "dev-secret-change-me")

# ── Logging ────────────────────────────────────────────────────────────────
LOG_LEVEL = os.getenv("MCP_LOG_LEVEL", "INFO")

# ── Explicit legacy-site bridge (Wix) ───────────────────────────────────────
# Use the legacy Wix site/API settings for compatibility, while allowing MCP-
# specific overrides. Sync remains an explicit operator action (preview +
# confirmation) even when the existing credentials are present.
WIX_API_KEY = os.getenv("MCP_WIX_API_KEY") or os.getenv("WIX_API_KEY", "")
WIX_SITE_ID = os.getenv("MCP_WIX_SITE_ID") or os.getenv("WIX_SITE_ID", "")
# The project the public site reads its blog from. `WIX_SITE_ID` is the Editor
# project, which is legacy: a post written there is published but never served,
# because www.susimacdonald.com renders the Headless project's blog. Anything
# that *reads or writes what a visitor sees* must use this id instead.
WIX_BLOG_SITE_ID = (
    os.getenv("MCP_WIX_BLOG_SITE_ID") or os.getenv("WIX_CMS_SITE_ID") or WIX_SITE_ID
)
WIX_COLLECTION_ID = os.getenv("MCP_WIX_COLLECTION_ID") or os.getenv("WIX_COLLECTION_ID", "Recipes")

# The Headless project is the only target a visitor sees: www.susimacdonald.com
# renders it. The Editor project above is legacy and anything written to its
# `Recipes` collection is published into a page nothing renders.
#
# Headless listings live in a purpose-built typed collection (`Listings`), not in
# the Editor's template-named `Recipes` collection, so the two are not
# interchangeable: `WIX_COLLECTION_ID` is the legacy shape and this is the
# current one.
WIX_HEADLESS_SITE_ID = (
    os.getenv("MCP_WIX_HEADLESS_SITE_ID") or WIX_BLOG_SITE_ID
)
WIX_HEADLESS_LISTINGS_COLLECTION = os.getenv(
    "MCP_WIX_HEADLESS_LISTINGS_COLLECTION", "Listings",
)
WIX_HEADLESS_ENABLED = os.getenv(
    "MCP_WIX_HEADLESS_ENABLED",
    "true" if WIX_API_KEY and WIX_HEADLESS_SITE_ID else "false",
).lower() == "true"

# Where a listing is written. The Editor project's `Recipes` collection is
# retired: the site renders the Headless project's `Listings` collection, so a
# listing written to `Recipes` is published into a page nothing reads. When a
# Headless project is configured it is the listing target, and `WIX_SITE_ID`
# above remains only as the legacy fallback.
WIX_LISTINGS_SITE_ID = WIX_HEADLESS_SITE_ID if WIX_HEADLESS_ENABLED else WIX_SITE_ID
WIX_LISTINGS_COLLECTION = (
    WIX_HEADLESS_LISTINGS_COLLECTION if WIX_HEADLESS_ENABLED else WIX_COLLECTION_ID
)
WIX_SYNC_ENABLED = os.getenv(
    "MCP_WIX_SYNC_ENABLED", "true" if WIX_API_KEY and WIX_SITE_ID else "false",
).lower() == "true"
# Automatic Wix updates (queued after an MCP approval) are paced, not dropped:
# one publication may touch many listings at once, and rewriting dozens of live
# pages in a single day is a bulk change nobody asked to review. The worker
# claims at most this many automatic updates in any rolling 24 hours and picks
# other queued work meanwhile; the remainder stays queued for the next window.
# Operator-triggered syncs are never paced. 0 or negative disables the cap.
WIX_AUTOMATIC_UPDATES_PER_DAY = int(os.getenv("MCP_WIX_AUTOMATIC_UPDATES_PER_DAY", "25"))
# How long a sync waits for another sync that is creating the same Wix Media
# Manager folder. On timeout it fails instead of creating a duplicate folder.
WIX_MEDIA_FOLDER_LOCK_WAIT_SECONDS = float(
    os.getenv("MCP_WIX_MEDIA_FOLDER_LOCK_WAIT_SECONDS", "60")
)
WIX_API_BASE = os.getenv("WIX_API_BASE", "https://www.wixapis.com").rstrip("/")
WIX_SITE_BASE_URL = os.getenv("WIX_SITE_BASE_URL", "https://www.susimacdonald.com").rstrip("/")

# Wix Multilingual: off, and it cannot be turned on for this site.
#
# Spanish listing copy does **not** live in the Translation Manager. The headless
# project — the one that publishes the site — has no Multilingual property and no
# `Listings` translation schema, so a write there can only ever fail. The Spanish
# is carried on the row (`titleEs`, `summaryEs`, `descriptionEs`,
# `metaDescriptionEs`) and recovered from the legacy Editor project by
# `scripts/migrate-listing-spanish.mjs` on the site side; the Astro views choose
# the language per render. This writer targeted the retired Editor `Recipes`
# collection and its field names.
#
# Leaving it enabled made every sync burn a model call, fail, and report
# `Spanish: failed` on 200+ listings — a permanent false alarm that trains people
# to ignore the one status that matters. Set it only if a site is moved back to a
# project with Multilingual enabled and a matching schema.
WIX_SPANISH_LOCALE = os.getenv("MCP_WIX_SPANISH_LOCALE", "es")
WIX_SPANISH_ENABLED = os.getenv("MCP_WIX_SPANISH_ENABLED", "false").lower() == "true"
# Mark written Spanish fields as ready to publish so the /es pages serve them.
# Set false to stage copy in the Translation Manager for human review instead.
WIX_SPANISH_PUBLISH = os.getenv("MCP_WIX_SPANISH_PUBLISH", "true").lower() == "true"

# A sale listing whose source never states presale/resale/rental is treated as a
# presale: Wix copy must not be blocked on a missing label, and an unclassified
# new development is a presale by house convention. Set to "unknown" to keep the
# old behaviour of refusing to write copy without a source-backed type.
DEFAULT_LISTING_TYPE = os.getenv("MCP_DEFAULT_LISTING_TYPE", "Presale").strip()

# ── Scheduled freshness (S7) ───────────────────────────────────────────────
# A listing crosses the 90/365-day thresholds, or its Drive source stops being
# shared, without any source change; nothing republishes the notice until a
# person acts. S7 makes that automatic through the existing scanner and delivery
# obligation, with two global shell settings (never per tenant):
#
#   * the pass is a **dry run by default** — it reports what it would change and
#     writes nothing. Turning it on is one shell setting for the whole fleet.
#   * a per-run cap bounds the blast radius: at most this many freshness updates
#     are queued in one scanner cycle. A global number, not a per-listing flag.
#
# `MCP_FRESHNESS_SCHEDULE_ENABLED=false` (default) keeps the pass read-only.
FRESHNESS_SCHEDULE_ENABLED = (
    os.getenv("MCP_FRESHNESS_SCHEDULE_ENABLED", "false").lower() == "true"
)
FRESHNESS_SCHEDULE_CAP = int(os.getenv("MCP_FRESHNESS_SCHEDULE_CAP", "25"))

# ── Pulse wire (MCP-native development feed) ───────────────────────────────
# Turns catalog change_events into Pulse "development wire" cards. Disabled by
# default; the generator is safe to run any time because it is watermark-based
# (each change event is processed at most once) and capped per run.
WIRE_ENABLED = os.getenv("MCP_WIRE_ENABLED", "false").lower() == "true"
# Maximum development groups processed per run (one LLM call per group).
WIRE_MAX_DEVS_PER_RUN = int(os.getenv("MCP_WIRE_MAX_DEVS_PER_RUN", "6"))
# Per-dev context caps so a single call stays small.
WIRE_MAX_DOCS_PER_DEV = int(os.getenv("MCP_WIRE_MAX_DOCS_PER_DEV", "2"))
WIRE_MAX_TEXT_CHARS = int(os.getenv("MCP_WIRE_MAX_TEXT_CHARS", "3000"))
WIRE_MAX_TOKENS = int(os.getenv("MCP_WIRE_MAX_TOKENS", "900"))
# Alert when an unresolved wire event sits behind the completion watermark for
# longer than the generation cadence. Delivery reuses the explicitly opted-in
# MCP lead-email recipients unless dedicated monitoring recipients are set.
WIRE_HEALTH_ALERT_AFTER_HOURS = int(os.getenv("MCP_WIRE_HEALTH_ALERT_AFTER_HOURS", "1"))
WIRE_HEALTH_EMAIL_RECIPIENTS = os.getenv(
    "MCP_WIRE_HEALTH_EMAIL_RECIPIENTS",
    os.getenv("MCP_LEAD_EMAIL_RECIPIENTS", os.getenv("RECIPIENT_EMAIL", "")),
)
WIRE_HEALTH_EMAIL_ENABLED = os.getenv(
    "MCP_WIRE_HEALTH_EMAIL_ENABLED",
    "true" if WIRE_HEALTH_EMAIL_RECIPIENTS else "false",
).lower() == "true"
WIRE_HEALTH_ALERT_SIGNATURE_KEY = "wire_health_alert_signature"
# Generated wire images are copied here and served from WIRE_IMAGE_BASE_URL.
WIRE_IMAGE_DIR = Path(os.getenv("MCP_WIRE_IMAGE_DIR", "/mnt/storage/reai_images_webp/wire"))
WIRE_IMAGE_BASE_URL = os.getenv(
    "MCP_WIRE_IMAGE_BASE_URL", "https://static.casamigo.net/property-images/wire"
).rstrip("/")
# Source PDFs summarised by the generator are copied here and served from
# WIRE_DOC_BASE_URL so the Pulse reader can embed the real document. Never use
# signed /mcp/ links here: cards must stay valid for the whole feed window.
WIRE_DOC_DIR = Path(os.getenv("MCP_WIRE_DOC_DIR", "/mnt/storage/reai_documents/wire"))
WIRE_DOC_BASE_URL = os.getenv(
    "MCP_WIRE_DOC_BASE_URL", "https://static.casamigo.net/documents/wire"
).rstrip("/")
# Public Property Listing URL base; the migrated Casamigo export slug is
# appended (the old Webflow slug, now resolved from the export snapshot).
WIRE_PROPERTY_BASE_URL = os.getenv(
    "MCP_WIRE_PROPERTY_BASE_URL", "https://www.casamigo.net/property"
).rstrip("/")
# Migrated Casamigo/Webflow property export: a JSON list of items, each with an
# `id` and `fieldData.slug`. wire.py resolves the public /property/<slug> URL
# from the development's linked item id without calling the Webflow API.
MCP_CASAMIGO_EXPORT_ITEMS = os.getenv(
    "MCP_CASAMIGO_EXPORT_ITEMS",
    "/mnt/storage/casamigo-export/latest/cms/property.items.json",
)


def ensure_dirs() -> None:
    """Create all runtime directories if missing."""
    for d in (DATA_DIR, STORAGE_DIR, LOGS_DIR):
        d.mkdir(parents=True, exist_ok=True)
