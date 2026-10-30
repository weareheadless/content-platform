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
| `main` | Monorepo layout, Oct 6 2026 snapshot | Canonical going forward |
| `feat/monorepo-mcp-layout` | `main` + current MCP code under `mcp/` | Review and merge into `main` |
| `feat/wix-rental-drive-import` | Flat `/MCP` tree (legacy shape) | **Frozen.** Only the live `/MCP` checkout tracks it. Do not merge. |

## What is still on the host only

- `/MCP` is still the live deployment directory and still tracks the flat
  branch. The running services (`mcp_admin`, `mcp_jobs`, `mcp_scanner`,
  `mcp_server`) read it through PM2 with `cwd=/MCP`, so it was deliberately not
  moved during this change.
- `/REAIupdate` has **no git remote**. It runs the Monday city-brochure cron and
  exists only on this disk. Backing it up is the next task.

## Follow-up, in order

1. Back up `/REAIupdate` (push it to this repo under `reaiupdate/`, or its own
   remote) before touching anything else.
2. Make the host directories checkouts of this repo rather than independent
   clones — e.g. clone to `/srv/content-platform` and point `/MCP` at
   `…/mcp` — then verify PM2 paths, `PYTHONPATH`, and the `data/` locations.
3. Move `/REAIupdate/webflow/wix_update.py` into `mcp/` (only MCP's Wix writer
   loads it; the legacy city-guide module imports just `Config` from it). This
   removes one direction of the current import cycle.
4. Replace the four `sys.path.insert("/MCP")` imports in `reaiupdate/` with one
   explicit read-only module boundary.
5. Pull the destination configuration (`WEBFLOW_SITE_ID`, `WIX_SITE_ID`, keys,
   base URLs) into a single shared registry. It is currently duplicated across
   `/MCP/.env` and `/REAIupdate/.env`.

## Verification for this change

- No file was moved on the host; `/MCP` and `/REAIupdate` are byte-identical to
  before the change.
- `rsync` into `mcp/` was additive: every file in the previous `mcp/` snapshot
  still exists in the live tree, so nothing in the repository was deleted.
- Test suites and service health are recorded in the pull request.
