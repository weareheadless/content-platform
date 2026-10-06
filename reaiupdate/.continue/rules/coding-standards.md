# Coding Standards

## General

- Use Python 3.10. The virtual environment is at `reai-venv/`
- Activate with: `source reai-venv/bin/activate`
- Run scripts with: `/REAIupdate/reai-venv/bin/python script.py`
- Environment variables in `.env` at project root, loaded via `python-dotenv`
- All new utility code goes in `lib/` — do not create new top-level packages
- Do not modify files in `reai-venv/` (virtual environment)

## When Editing

- ALWAYS read the actual file with `read_file` before editing — never guess contents
- Prefer reading large sections (100+ lines) over many small reads
- Use `grep_search` to find patterns across the codebase before editing
- When editing, include 3-5 lines of context before and after in oldString
- Reference `memories/repo/app-architecture.md` for the admin app blueprint

## Dependencies

- `requirements.txt` at project root — add new deps there if needed
- Key deps: fastapi, qdrant-client, google-generativeai, sentence-transformers,
  PyMuPDF, beautifulsoup4, pydantic, requests, Pillow, python-slugify

## External Services

- **Qdrant**: Vector DB (URL + API key in .env)
- **Webflow**: CMS (API key + collection IDs in .env)
- **Google Gemini**: LLM for enrichment, translation, extraction
- **Google Vision**: Image analysis (quota managed by lib/shared_quota.py)
- **Brevo**: Email sending (lib/send_email.py)
- **CloudConvert**: PDF conversion

## Never Do

- Never create new top-level directories — use existing structure
- Never touch `reai-venv/` — it's gitignored
- Never commit `.env` or `service-account.json`
- Never modify orchestration scripts (lite_orchestrator.py, webflow_sync.py) unless explicitly asked
