# REAI Migration Summary (2026-07-23)

The codebase was moved from `/root/REAIupdate/` to `/REAIupdate/` and reorganised from flat to structured directories. The venv was recreated from `requirements.txt` (132 packages vs original ~312).

Key changes:
- All scripts moved into subdirectories: `lib/`, `ingestion/`, `pipeline/`, `seo/`, `webflow/`, `intelligence/`, `orchestrators/`, `monitoring/`, `scripts/`, `bin/`, `data/`
- Cross-module imports updated with new paths (e.g. `from lib.shared_quota import ...`)
- Data file paths prefixed with `data/` (e.g. `"data/exchange_rates.json"`)
- Shell scripts moved to `bin/`, paths updated
- Orphan OCR test scripts and dead launch scripts removed
- Full details in `/REAIupdate/MIGRATION.md`
