# REAI Codebase Migration

> Written 2026-07-23 — for the next AI that touches this project.

## What happened

The entire codebase was moved from `/root/REAIupdate/` to `/REAIupdate/` and
reorganised from a flat directory into a structured layout. The Python venv was
recreated from scratch with only the packages actually needed by the active
pipeline.

## Directory structure

```
/REAIupdate/
├── lib/              Shared utilities (quota, models, LLM helpers, prompts)
├── core/             Core package (services, extractor) — existed before
├── processors/       Abstract processor base — existed before
├── ingestion/        Active extraction modules (universal_extractor, extraction_helper)
├── pipeline/         Active pipeline scripts (dev_processor, price_updater, etc.)
├── seo/              SEO listing generation
├── webflow/          Webflow CMS sync scripts
├── intelligence/     Market intelligence, widgets, reports
├── orchestrators/    Pipeline controllers (orchestrator.py, app.py, etc.)
├── monitoring/       Maintenance & monitoring scripts
├── scripts/          One-off utilities & debugging
├── bin/              Launch shell scripts
├── data/             JSON state/cache files
├── dev_data/         Development source JSON files
├── investment_analysis/
├── templates/        HTML templates for the FastAPI dashboard
├── requirements.txt  Pinned dependencies
├── MIGRATION.md      This file
├── .env              Environment variables
├── service-account.json
└── index.txt         Development index
```

## Files renamed

- `seo_listings_sync.virtualtour.py` → `seo/seo_listings_sync_virtualtour.py`
- `dbupdate-rawdata.py` → `ingestion/dbupdate_rawdata.py`

## Import path changes

All cross-module imports were updated. The pattern is:

| Old import | New import |
|---|---|
| `from shared_quota import ...` | `from lib.shared_quota import ...` |
| `from llm_utils import ...` | `from lib.llm_utils import ...` |
| `from prompts import ...` | `import lib.prompts as prompts` |
| `from exchange_rate_manager import ...` | `from lib.exchange_rate_manager import ...` |
| `from geospatial_agent import ...` | `from pipeline.geospatial_agent import ...` |
| `from extraction_helper import ...` | `from ingestion.extraction_helper import ...` |
| `from universal_extractor import ...` | `from ingestion.universal_extractor import ...` |
| `from news_processor import ...` | `from pipeline.news_processor import ...` *(since removed)* |
| `from webflow_sync import ...` | `from webflow.webflow_sync import ...` |
| `from qdrant_utils import ...` | `from lib.qdrant_utils import ...` |
| `from send_email import ...` | `from lib.send_email import ...` |
| `from shared_utils import ...` | `from lib.shared_utils import ...` |
| `from shared_models import ...` | `from lib.shared_models import ...` |
| `core/` imports unchanged | `from core import services` / `from core import extractor` |

## Data file paths

Files previously at root (`exchange_rates.json`, `orchestrator_state.json`, etc.)
are now in `data/`. Code that references them was updated:

- `"exchange_rates.json"` → `"data/exchange_rates.json"`
- `"merged_developments.json"` → `"data/merged_developments.json"`
- `"orchestrator_state.json"` → `"data/orchestrator_state.json"`
- `"pick_history.json"` → `"data/pick_history.json"`
- `"image_cache.json"` → `"data/image_cache.json"`
- `"exchange_rate.json"` → `"data/exchange_rate.json"`

## Removed scripts (orphans)

These were OCR test scripts and pipeline experiments that were never called by
the active pipeline (`orchestrator.py` PIPELINE_SCRIPTS). Removed to simplify:

**Ingestion (OCR tests):**
- `extract_camelot.py`, `extract_layoutparser.py`, `extract_pdfplumber.py`,
  `extract_pypdf.py`, `ocr_simple_subprocess.py`, `ocr_subprocess.py`,
  `utils_pdf.py`, `dbupdate_rawdata.py`, `update_qdrantv4.py`

**Pipeline orphans:**
- `campaign_synthesizer.py`, `news_processor.py`, `delivery_date_extractor.py`,
  `enrich_total_units.py`, `floorplan_processor.py`, `price_updaterv2.py`

**Other:**
- `generate_rss.py`

**Dead shell scripts (removed):**
- `launch_2npass.sh`, `launch_3rdpass.sh`, `launch_campaign.sh`,
  `launch_news_processor.sh`, `launch_news.sh`, `launch_v4.sh`

## Shell scripts

All launch scripts now live in `bin/`. Their internal paths were updated:
- `/root/REAIupdate/` → `/REAIupdate/`
- Script references updated for moved files (e.g. `orchestrator.py` →
  `orchestrators/orchestrator.py`)

## Virtual environment

- Recreated from `requirements.txt` (132 packages vs original ~312)
- Previously at `/root/REAIupdate/reai-venv/`, now at `/REAIupdate/reai-venv/`
- Owned by `admin:admin`
- **Warning**: scripts are meant to be run from the project root
  (`/REAIupdate/`) as the working directory

## Removed packages (only needed by orphan scripts)

`camelot-py`, `layoutparser`, `paddlepaddle`, `paddleocr`,
`opencv-python-headless`, `pdfplumber`, `feedgen`, `psutil`, `lxml`

## If something breaks

1. **ImportError** — check if the module moved to a new subdirectory and update
   the import path (see table above).
2. **FileNotFoundError** — check if the file path needs a `data/` prefix.
3. **Shell script fails** — check that the script path in the launch script
   matches the new location (e.g. `orchestrators/orchestrator.py`).
4. **Venv not found** — ensure `VENV_PATH` in the shell script points to
   `/REAIupdate/reai-venv`.
5. **Old venv shebangs** — if you restore an old venv, run:
   `find /REAIupdate/reai-venv/bin -type f -exec sed -i
   's|/root/REAIupdate|/REAIupdate|g' {} +`
