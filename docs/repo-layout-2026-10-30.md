# Repo layout move — 2026-10-30

Record of the repository rename and the branch-layout correction. Read this
before moving files between `mcp/` and `reaiupdate/`, or before merging the
legacy branch.

## What changed

1. **The repository was renamed** `weareheadless/casamigo` →
   `weareheadless/content-platform`. GitHub redirects the old URL, so existing
   clones keep fetching and pushing.
2. **A monorepo-shaped branch now carries the current MCP code** as
   `mcp/…`, matching `main`'s layout (`mcp/`, `ops/`, `reaiupdate/`).

## Why

"Casamigo" is a *destination* — the Webflow site (`WEBFLOW_SITE_ID
686dd004…`). Wix (`WIX_SITE_ID 878460ca…`) is the other destination. The
repository is neither: it holds the systems that publish to them. Naming it
after a destination made every conversation about "casamigo" ambiguous between
the website, the repo, and the `/CASAMIGO` artifacts directory.

The systems are:

| System | Role | Publishes to |
|---|---|---|
| `mcp/` | New listings source: catalog, scanner, jobs, admin | Casamigo (Webflow) and Wix |
| `reaiupdate/` | Legacy research/content pipeline | Casamigo (Webflow) |

Destinations are configuration, not code: a site ID, an API key and a base URL
each. They belong in one shared registry, not duplicated per system.

## The branch problem this fixes

`main` and `feat/wix-rental-drive-import` had **incompatible trees**:

- `main` root: `.gitignore`, `docs/`, `mcp/`, `ops/`, `reaiupdate/`
- `feat/wix-rental-drive-import` root: `AGENTS.md`, `mcp_server/`, `scripts/`, …

The second is the `/MCP` working directory committed as if it were the whole
repository. Merging it into `main` would have moved every MCP file to the repo
root. That branch is **not** a merge candidate and must not be merged.

## Branches

| Branch | Contents | Use |
|---|---|---|
| `main` | Monorepo layout — **what the host runs** | Canonical |
| `feat/wix-rental-drive-import` | Flat `/MCP` tree (legacy shape) | **Frozen.** Nothing tracks it. Do not merge. |

## Host checkout migration (done, 2026-10-30)

`/MCP` and `/REAIupdate` are now symlinks into a single checkout:

```
/srv/content-platform/            git checkout of main
/srv/content-platform/mcp/        was /MCP
/srv/content-platform/reaiupdate/ was /REAIupdate
/MCP          -> /srv/content-platform/mcp
/REAIupdate   -> /srv/content-platform/reaiupdate
```

Because every absolute path still resolves, PM2 (`cwd=/MCP`, the shared venv at
`/REAIupdate/reai-venv/bin/python`), the nine cron entries and the config
defaults (`DATA_DIR`, `REAI_ROOT`, `GOOGLE_APPLICATION_CREDENTIALS`) needed no
change.

What moved: only runtime state that is not in git — `data/`, `reai-venv/`,
`qa/`, `logs`, `.env`, credentials — plus the two directories themselves. The
old trees are kept as `/MCP.pre-migration` and `/REAIupdate.pre-migration`;
`/tmp/opencode/rollback-checkout.sh` reverses the cutover.

Prerequisite code changes, both on `main`:

- `reaiupdate/` now imports itself as `reaiupdate.*` instead of `REAIupdate.*`.
  The old name only resolved because the directory was the absolute path
  `/REAIupdate` with `/` on `sys.path`; inside the checkout the import name
  matches the directory and `REPO_ROOT.parent` is the import root.
- `scripts/migrate.py` and `scripts/dbfix.py` read their Qdrant and Together
  credentials from `.env` instead of hardcoding them, so they can be tracked.
  **The leaked credentials still need rotating** (see `MIGRATION-NOTES.md`).

Verification: a fresh clone of `main` is identical to the live source
(`rsync -n` clean apart from mtimes), `git status` is empty from inside both
`/MCP` and `/REAIupdate`, `/MCP` tests 851 pass, `reaiupdate` 140 + 23 pass, 78
scripts answer `--help`, 22 shell scripts pass `bash -n`, 272 of 273 Python
files compile, and a durable `sync_webflow_status` job completed end to end
after the cutover.

## Follow-up, in order

1. Move `/REAIupdate/webflow/wix_update.py` into `mcp/` (only MCP's Wix writer
   loads it; the legacy city-guide module imports just `Config` from it). This
   removes one direction of the current import cycle.
2. Replace the `sys.path.insert("/MCP")` imports in `reaiupdate/` with one
   explicit read-only module boundary. Six modules import `mcp_server`.
3. Pull the destination configuration (`WEBFLOW_SITE_ID`, `WIX_SITE_ID`, keys,
   base URLs) into a single shared registry. It is currently duplicated across
   `/MCP/.env` and `/REAIupdate/.env`.
4. Delete `/MCP.pre-migration` and `/REAIupdate.pre-migration` once the cutover
   has run for a week. `/REAIupdate.pre-migration` also holds the only copy of
   the legacy git history (2.4 GB), including the committed credentials; if that
   history is worth keeping, save it as a bundle off-host first.
5. Two dead scripts have been broken since the original snapshot and are
   referenced nowhere: `reaiupdate/orchestrators/orchestratorpartial.py`
   (IndentationError) and `reaiupdate/webflow/related_properties_updater.py`
   (`ArgumentParser.add`). Delete or fix them.

## Verification for the original layout change

- No file was moved on the host during that change; the two trees were
  byte-identical afterwards.
- `rsync` into `mcp/` was additive: every file in the previous `mcp/` snapshot
  still exists in the live tree, so nothing in the repository was deleted.
