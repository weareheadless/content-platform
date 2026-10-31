# Migration notes

> **Historical record of the 2026-10-06 snapshot.** The repository has since
> been renamed to `content-platform` and the branches were restructured; read
> [`docs/repo-layout-2026-10-30.md`](docs/repo-layout-2026-10-30.md) for the
> current state. The exclusions and the rotation checklist below still apply.

This repository was created on **2026-10-06** as a *source-only snapshot* of the
two live systems. It has a fresh Git history — the original `/MCP` and
`/REAIupdate` Git repositories (and their possibly secret-containing history)
were deliberately **not** imported.

## How the snapshot was made

- `/MCP` → `mcp/` and `/REAIupdate` → `reaiupdate/` via `rsync`.
- Excluded everywhere: `.git/`, `reai-venv/`, `qa/`, `data/`, `logs/`,
  `storage/`, `__pycache__/`, `*.pyc`, `*.log`, `*.db`, `.env*`, `token.json`,
  `credentials.json`, `service-account.json`, PM2 logs, caches.
- `reaiupdate/docs/architecture-v2.md` was sanitized in the copy (API keys
  redacted) before import.

## Excluded on purpose — contains embedded credentials

These files exist on the host and are part of the legacy/infra picture, but
were **excluded from this repo** because they hard-code secrets. They must be
sanitized and their credentials rotated before they can be committed:

- `reaiupdate/bin/launch_seo_listings.sh`
- `reaiupdate/bin/launch_orchestrator.sh`
- `reaiupdate/bin/launch_1dev.sh`
- `reaiupdate/bin/launch_priceupdater.sh`
- `reaiupdate/bin/launch_imageprocessor.sh`
- `reaiupdate/bin/launch_orch.sh`
- `reaiupdate/bin/launch_orchestrator_updater.sh`
- `reaiupdate/bin/launch_devprocessor.sh`
- `reaiupdate/bin/launch_webflowsync.sh`
- `reaiupdate/bin/launch_priceupdater.py`

`reaiupdate/scripts/migrate.py` and `reaiupdate/scripts/dbfix.py` were on this
list; both now read their Qdrant and Together credentials from `.env` and are
tracked. **The credentials they used to embed are still live and still need
rotating** — sanitising the files does not un-leak them.

## Rotation checklist (do on the host, not in this repo)

- [ ] Every credential embedded in the files above (Qdrant, Together, etc.).
- [ ] The Qdrant and Together keys previously hardcoded in
      `reaiupdate/scripts/{migrate,dbfix}.py` (they were in git history on the
      old host repositories and in plain text on disk).
- [ ] Every credential that was printed during the October 2026 investigation
      (PM2 env dumps exposed values for several services).
- [ ] After rotation, replace embedded secrets with env lookups in the host
      files, then import the sanitized versions.

## Not imported yet

- `/CASAMIGO` (generated city HTML pages + screenshots) — artifacts, not source.
- `/SEO`, `/FYE`, `/SOCIAL` — separate projects sharing the same PM2 daemon.
- `reaiupdate/qa/` (~370 MB of test output) — artifacts.
- `reaiupdate/dev_data/` **is** included (small JSON seed inputs the MCP reads).
