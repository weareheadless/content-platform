# Casamigo

Casamigo is one tenant of the MCP data layer. Its listing format is
investment-first: source-stated price range, sampled price/m², analyst memo,
price-list viewer, map, timeline and closing calculator.

See the [website stage](../ARCHITECTURE.md#2-generate-and-connect) and
[delivery rules](../listing-rules.md#deliver-only-approved-changes).
The Casamigo adapter lives in `mcp/mcp_server/payload_listing.py`.

## Documents

| Document | Scope |
|---|---|
| [`payload-route-and-category-strategy.md`](payload-route-and-category-strategy.md) | Payload route and category migration analysis |
