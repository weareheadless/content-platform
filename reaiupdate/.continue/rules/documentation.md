# Documentation Resources

## Project Documentation

- **Migration guide**: `MIGRATION.md` — documents the codebase restructure from `/root/REAIupdate/` to `/REAIupdate/`
- **Requirements**: `requirements.txt` at project root
- **Architecture blueprints**:
  - Admin app: `memories/repo/app-architecture.md`
  - General architecture: `memories/repo/architecture.md`
  - Skill definitions: `memories/repo/skills.md`

## External Documentation

- **Qdrant**: https://qdrant.tech/documentation/
- **Webflow API v2**: https://developers.webflow.com/reference/
- **Google Gemini**: https://ai.google.dev/gemini-api/docs
- **FastAPI**: https://fastapi.tiangolo.com/
- **Bootstrap 5**: https://getbootstrap.com/docs/5.3/

## When Implementing

- Read `MIGRATION.md` first for import path conventions
- Read `memories/repo/app-architecture.md` for the admin app blueprint
- Check `.env` for available configuration variables (API keys, collection IDs, URLs)
- Reference `lib/prompts.py` for the prompt templates used in content generation
- Reference `webflow/webflow_translation_sync.py` for the list of `RICH_TEXT_FIELDS`
