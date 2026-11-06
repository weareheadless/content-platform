# Static assets / CSS → Cloudflare CDN

Status: **inventory complete, cutover not started**. Phase 4 of `OPERATIONS.md` §7.

## What is served today

Nginx `static.casamigo.net` (origin = this host):

| URL path | Origin directory | Used by |
|---|---|---|
| `/city-css/` | `/mnt/storage/reai_assets/city/` | Webflow city templates (extensionless path to dodge Cloudflare edge cache; 60s TTL) |
| `/assets/` | `/mnt/storage/reai_assets/` | Pulse release bundles (`/assets/pulse/<release>/…`), shared JS/CSS |
| `/property-images/`, `/floor-plans/`, `/unit-images/`, `/documents/`, `/videos/` | `/mnt/storage/reai_*` | listings, CMS |
| `/mcp/` | `/MCP/storage/` | signed, expiring MCP document links (do not move to a public CDN) |
| `/MCP/` | `mcp_landing` `127.0.0.1:8766` | dynamic preview pages |

The comment in the nginx config ("Cloudflare does not edge-cache...") indicates
`static.casamigo.net` is already behind Cloudflare. There is no automated job
that publishes CSS today — updates are manual/staged.

## Plan (each step independently revertible)

1. **Edge cache first (no origin move):** confirm the domain is proxied
   (orange cloud); add a cache rule for `/city-css/*` and `/assets/*`
   (cache everything, short TTL + purge on deploy). This is configuration-only
   and removes load from the origin without changing any URLs.
2. **Mirror to R2:** create a bucket, sync `/mnt/storage/reai_assets/` (and the
   city CSS dir) to it with a small versioned script; serve via a custom domain
   (e.g. `cdn.casamigo.net`) or an R2 binding.
3. **Flip consumers:** update Webflow embed URLs from
   `static.casamigo.net/city-css/...` and `/assets/...` to the CDN host.
   Verify city pages + Pulse + listings before/after.
4. **Retire origin aliases:** once no consumer references them, remove the
   `/city-css/` and `/assets/` nginx aliases (**archive the conf first**:
   copy to `archive/nginx-static-casamigo-<date>.conf`).

Keep `/mcp/` (signed links) and `/MCP/` (dynamic proxy) on the origin — they
are not static CDN content.

## Notes

- A Cloudflare API token exists in `/SOCIAL/site-agent/.env` (unused here);
  first verify it has R2 + cache permissions before step 2.
- Do not enable "cache everything" for `/api/*` — `/api/news/` and
  `/api/pulse*` must stay dynamic.
- Rollback for step 3 is the URL flip back; step 1 by deleting the cache rule;
  step 4 by restoring the archived nginx conf and `nginx -s reload`.
