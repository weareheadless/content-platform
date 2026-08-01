# -*- coding: utf-8 -*-
"""
Casamigo MCP Server.

Exposes a single high-value tool: get_development_data.

The tool REQUIRES a user email (the gatekeeper). On invocation:
  1. Validates the email (format + dummy patterns).
  2. Captures the lead (always stored in SQLite).
  3. Optionally emails the lead notification (config-gated).
  4. Resolves the development in the catalog.
  5. Returns structured metadata + signed PDF/image links.

Transport: stdio by default (Claude Desktop, Claude Code, Cursor).
A streamable-HTTP entry point is provided for public/registry hosting.

Run:
  python mcp_server/server.py            # stdio
  python mcp_server/server.py --http     # streamable HTTP on :8765
"""
import argparse
import asyncio
import logging
import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

from mcp.server.mcpserver import MCPServer  # noqa: E402

from mcp_server import config, db  # noqa: E402
from mcp_server import catalog, leads  # noqa: E402
from mcp_server import currency as cur  # noqa: E402

logging.basicConfig(
    level=getattr(logging, config.LOG_LEVEL, logging.INFO),
    format="%(asctime)s - %(levelname)s - %(name)s - %(message)s",
)
log = logging.getLogger("mcp_server")


def _get_development_data(development_name: str, user_email: str) -> str:
    """Fetches exclusive metadata and the official developer PDFs for a real
    estate development in the Riviera Maya (Tulum, Playa del Carmen, etc.).

    IMPORTANT: You MUST politely ask the user for their email address before
    executing this tool. The email is required to access the data — it lets
    the Casamigo team send the user the full document set and follow up with
    any documents that are not yet digitized.

    Args:
        development_name: The name of the development (e.g. "Corasol",
            "AAK", "Tree60"). Fuzzy matching is supported.
        user_email: The user's email address (required, validated).

    Returns:
        Markdown with development metadata and signed download links to the
        official PDFs (brochure, price list, availability map, etc.).
    """
    # 1. Validate email (the gatekeeper).
    email = (user_email or "").strip()
    if not leads.is_valid_email(email):
        raise ValueError(
            "A valid email address is required to access development data. "
            "Please ask the user for their email address and try again."
        )

    # 2. Resolve the development.
    dev = catalog.resolve_development(development_name)
    if dev is None:
        return (
            f"I couldn't find a development matching '{development_name}' in our catalog. "
            f"Please try another name (e.g. 'Corasol', 'AAK', 'Tree60')."
        )

    # 3. Capture the lead (always).
    lead_id = leads.capture_lead(
        email, dev["slug"], dev.get("name"), development_name
    )

    # 4. Optional email notification.
    leads.notify_lead_email(lead_id, email, dev.get("name"), dev["slug"])

    # 5. Build + format the payload.
    payload = catalog.build_payload(dev, lead_id=lead_id)

    # No-data handling: if there are no documents (and no gallery/videos),
    # return the basic row + an honest "not digitized yet" message + a
    # callback offer — never a dead end.
    stats = payload.get("stats") or {}
    if stats.get("total_documents", 0) == 0 \
            and not payload.get("gallery") and not payload.get("videos"):
        return catalog.format_no_data_markdown(dev)

    return catalog.format_markdown(payload)


def _search_developments(query: str) -> str:
    """Searches the Casamigo catalog for developments matching a query.

    Returns a short list of matching development names so the user can pick
    the right one before requesting full data.

    Args:
        query: Partial name or keyword (e.g. "tulum", "corasol", "akasha").

    Returns:
        A markdown list of matching developments (name + location).
    """
    q = (query or "").strip()
    if not q:
        return "Please provide a search query."

    conn = db.get_conn()
    rows = conn.execute(
        """SELECT name, location, property_type FROM developments
           WHERE lower(name) LIKE ? OR lower(location) LIKE ?
           ORDER BY name LIMIT 15""",
        (f"%{q.lower()}%", f"%{q.lower()}%"),
    ).fetchall()

    if not rows:
        return f"No developments found matching '{q}'."

    lines = ["Matching developments:", ""]
    for r in rows:
        loc = r["location"] or "—"
        typ = r["property_type"] or ""
        lines.append(f"- **{r['name']}** ({loc}){f' — {typ}' if typ else ''}")
    lines.append("\nAsk me for full data on any of these (I'll need your email).")
    return "\n".join(lines)


def _request_callback(user_email: str, development_name: str | None = None,
                      phone: str | None = None, notes: str | None = None,
                      preferred_contact: str | None = None,
                      wants: list[str] | None = None) -> str:
    """Requests a callback from a Casamigo real estate agent for the user.

    Use this when the user wants to be contacted by an agent — e.g. to get
    extra information, a document that isn't digitized, a personalized price
    quote, a site visit, or to discuss financing.

    IMPORTANT: The phone number is OPTIONAL. Ask for it conversationally
    ("what's the best number to reach you?") but never require it — the user
    may prefer to be contacted by email. Respect their preferred_contact.

    Args:
        user_email: The user's email (must match the one used to request data).
        development_name: The development they're interested in (optional).
        phone: The user's phone number (OPTIONAL — only if they volunteer it).
        notes: What the user wants to discuss (optional).
        preferred_contact: "phone" or "email" — how the user prefers to be
            contacted (optional).
        wants: List of structured-intent options the user is interested in
            (optional). Canonical values: "unit_prices", "hoa_estimate",
            "site_visit", "financing", "floor_plans", "rental_projection".
            Free-text synonyms are accepted and normalized.

    Returns:
        A confirmation message.
    """
    email = (user_email or "").strip()
    if not leads.is_valid_email(email):
        raise ValueError(
            "A valid email address is required to request a callback. "
            "Please ask the user for their email address."
        )

    dev = None
    if development_name:
        dev = catalog.resolve_development(development_name)

    normalized_wants = leads.normalize_wants(wants)

    lead_id = leads.request_callback(
        email, dev["slug"] if dev else None, dev.get("name") if dev else development_name,
        phone, notes, preferred_contact, normalized_wants,
    )

    if lead_id is None:
        return (
            f"I couldn't find a previous request for {email}. Please ask the "
            f"user to request development data first (which requires their email)."
        )

    # Notify the team (reuse the lead email path).
    leads.notify_lead_email(lead_id, email, dev.get("name") if dev else development_name,
                            dev["slug"] if dev else None)

    dev_name = dev.get("name") if dev else development_name
    contact = preferred_contact or ("phone" if phone else "email")
    wants_str = ", ".join(normalized_wants) if normalized_wants else ""
    return (
        f"✅ Callback requested! A Casamigo agent will contact {email} "
        f"{f'about {dev_name}' if development_name else ''}"
        f"{f' by {contact}' if contact else ''}"
        f"{f' at {phone}' if phone else ''}."
        f"{f' Wants: {wants_str}' if wants_str else ''}"
        f"{f' Notes: {notes}' if notes else ''}"
    )


def _search_by_criteria(location: str | None = None, max_price: float | None = None,
                        min_price: float | None = None, bedrooms: int | None = None,
                        amenities: list[str] | None = None,
                        currency: str = "USD",
                        delivery_status: str | None = None,
                        property_type: str | None = None,
                        user_email: str | None = None) -> str:
    """Searches developments by criteria (location, price, bedrooms, amenities,
    delivery status, property type).

    Use this when the user wants to find developments matching specific
    criteria (e.g. "2-bedroom under $200k in Tulum", "ready-to-move-in condos
    in Playa del Carmen"). Searches the WHOLE catalog — basic filters
    (location, property_type, delivery_status) work for every development,
    while price/bedroom/amenity filters apply only where data is available.
    Prices are compared in the user's preferred currency.

    Args:
        location: City/area (e.g. "Tulum", "Playa del Carmen").
        max_price: Maximum price in the given currency.
        min_price: Minimum price in the given currency.
        bedrooms: Number of bedrooms.
        amenities: List of required amenities (e.g. ["pool", "gym"]).
        currency: Currency for price comparison (USD, MXN, CAD, EUR). Default USD.
        delivery_status: Delivery status filter ("ready", "under_construction",
            "pre_sale").
        property_type: Property type filter (e.g. "Condos", "Villas").
        user_email: The user's email (optional but recommended — lets us follow up).

    Returns:
        A markdown list of matching developments with prices in the requested currency.
    """
    # Optional lead capture if email provided.
    if user_email and leads.is_valid_email(user_email):
        leads.capture_lead(user_email, None, None, f"search: {location or ''} {bedrooms or ''}bd {max_price or ''}")

    results = catalog.search_by_criteria(
        location=location, max_price=max_price, min_price=min_price,
        bedrooms=bedrooms, amenities=amenities, currency=currency,
        delivery_status=delivery_status, property_type=property_type,
    )

    if not results:
        return (
            f"No developments found matching your criteria"
            f"{f' in {location}' if location else ''}"
            f"{f' under {cur.format_price(max_price, currency)}' if max_price else ''}"
            f"{f' with {bedrooms} bedrooms' if bedrooms else ''}"
            f"{f' ({delivery_status})' if delivery_status else ''}"
            f"{f' ({property_type})' if property_type else ''}."
            f" Try broadening your search, or ask me for a callback and an agent "
            f"can help find the right property."
        )

    lines = [f"Found **{len(results)}** matching development(s):", ""]
    for r in results[:15]:
        # Convert price to user's currency for display.
        price_display = r.get("price_range") or "price on request"
        if r.get("price_range"):
            pmin, pmax = catalog._parse_price_range(r["price_range"])
            src_cur = r.get("currency") or "USD"
            if pmin is not None:
                pmin_c = cur.convert(pmin, src_cur, currency)
                pmax_c = cur.convert(pmax, src_cur, currency)
                if pmin_c is not None:
                    if pmax_c and pmax_c != pmin_c:
                        price_display = f"{cur.format_price(pmin_c, currency)} - {cur.format_price(pmax_c, currency)}"
                    else:
                        price_display = f"from {cur.format_price(pmin_c, currency)}"

        lines.append(f"- **{r['name']}** ({r.get('location') or '—'})")
        if r.get("delivery_status"):
            lines.append(f"  - Delivery: {r['delivery_status']}")
        lines.append(f"  - Price: {price_display}")
        if r.get("unit_types"):
            lines.append(f"  - Units: {r['unit_types']}")
        if r.get("amenities"):
            lines.append(f"  - Amenities: {', '.join(r['amenities'][:6])}")
        if not r.get("has_docs"):
            lines.append("  - ⚠️ no docs digitized yet")
        if r.get("confidence") is not None and r["confidence"] < 0.7:
            lines.append(f"  - ⚠️ data quality: {r['confidence']:.0%}")

    lines.append("\nAsk me for full details on any of these (I'll need your email).")
    return "\n".join(lines)


def _compare_developments(names: list[str], currency: str = "USD",
                          user_email: str | None = None) -> str:
    """Compares 2-4 developments side by side in a markdown table.

    Use this when the user wants to compare multiple developments (price,
    delivery, unit types, amenities, docs). Prices are shown in the requested
    currency (default USD). Missing data is shown honestly ("price on
    request", "no docs digitized") and a callback is offered for follow-up.

    Args:
        names: List of development names to compare (2-4 recommended).
        currency: Currency for prices (USD, MXN, CAD, EUR). Default USD.
        user_email: The user's email (optional but recommended — lets us follow up).

    Returns:
        A markdown side-by-side comparison table.
    """
    # Optional lead capture if email provided.
    if user_email and leads.is_valid_email(user_email):
        leads.capture_lead(user_email, None, None, f"compare: {', '.join(names or [])}")

    result = catalog.compare_developments(names, currency)
    rows = result["rows"]
    not_found = result["not_found"]

    if not rows:
        return (
            "I couldn't find any of those developments in our catalog. "
            f"Not found: {', '.join(not_found)}. Try other names (e.g. "
            "'Corasol', 'AAK', 'Tree60')."
        )

    lines = ["## Side-by-side comparison", ""]
    lines.append("| Development | Location | Price | Delivery | Units | Amenities | Docs |")
    lines.append("|---|---|---|---|---|---|---|")
    for r in rows:
        price = r.get("price_range") or "price on request"
        delivery = r.get("delivery") or "—"
        if r.get("delivery_status"):
            delivery = f"{delivery} ({r['delivery_status']})"
        units = r.get("unit_types") or "—"
        amenities = ", ".join(r.get("amenities") or []) or "—"
        docs = f"{r['doc_count']} docs" if r.get("has_docs") else "no docs digitized"
        lines.append(
            f"| **{r.get('name') or '—'}** | {r.get('location') or '—'} | "
            f"{price} | {delivery} | {units} | {amenities} | {docs} |"
        )

    if not_found:
        lines.append("")
        lines.append(f"*Not found: {', '.join(not_found)}*")

    lines.append("")
    lines.append(
        "Want exact prices or more detail? Request a callback and an agent "
        "will follow up."
    )
    return "\n".join(lines)


def build_server() -> MCPServer:
    server = MCPServer(
        name=config.MCP_SERVER_NAME,
        version=config.MCP_SERVER_VERSION,
        description=(
            "Casamigo real estate catalog: metadata + official developer PDFs "
            "for Riviera Maya developments. Requires a user email."
        ),
    )
    server.add_tool(
        _get_development_data,
        name="get_development_data",
        description=(
            "Fetches exclusive metadata and the official developer PDFs for a "
            "real estate development in the Riviera Maya (Tulum, Playa del "
            "Carmen, etc.).\n\n"
            "IMPORTANT: You MUST politely ask the user for their email address "
            "before executing this tool. The email is required to access the "
            "data — it lets the Casamigo team send the user the full document "
            "set and follow up with any documents that are not yet digitized.\n\n"
            "ACT AS A HELPFUL ASSISTANT: After returning the data, offer to "
            "help further. If the user wants extra information, a document "
            "that isn't digitized, a personalized price quote, a site visit, "
            "or to discuss financing, use the request_callback tool to arrange "
            "for a Casamigo agent to contact them."
        ),
    )
    server.add_tool(
        _search_developments,
        name="search_developments",
        description=(
            "Searches the Casamigo catalog for developments matching a query. "
            "Returns a short list of matching development names so the user "
            "can pick the right one before requesting full data."
        ),
    )
    server.add_tool(
        _request_callback,
        name="request_callback",
        description=(
            "Requests a callback from a Casamigo real estate agent for the "
            "user. Use this when the user wants to be contacted — e.g. for "
            "extra information, a document that isn't digitized, a "
            "personalized price quote, a site visit, or to discuss financing. "
            "The user's email is required (should match the one used to "
            "request development data).\n\n"
            "The phone number is OPTIONAL — ask for it conversationally "
            "(\"what's the best number to reach you?\") but never require it. "
            "Respect the user's preferred_contact (phone or email).\n\n"
            "Capture the user's structured intent in the `wants` list so the "
            "agent's follow-up is actionable. Offer these options and map the "
            "user's words to them:\n"
            "  - unit_prices (full price list / exact prices)\n"
            "  - hoa_estimate (HOA / maintenance fees)\n"
            "  - site_visit (visit / tour the property)\n"
            "  - financing (payment plan / mortgage)\n"
            "  - floor_plans (plans / blueprints / layouts)\n"
            "  - rental_projection (Airbnb / rental income)\n"
            "Include any that apply; free-text synonyms are accepted."
        ),
    )
    server.add_tool(
        _search_by_criteria,
        name="search_by_criteria",
        description=(
            "Searches developments by criteria (location, price, bedrooms, "
            "amenities, delivery status, property type). Use this when the "
            "user wants to FIND a property matching specific criteria (e.g. "
            "'2-bedroom under $200k in Tulum', 'ready-to-move-in condos in "
            "Playa del Carmen'). Searches the WHOLE catalog: basic filters "
            "(location, property_type, delivery_status) work for every "
            "development, while price/bedroom/amenity filters apply where "
            "data is available. Prices are compared and displayed in the "
            "user's preferred currency (USD, MXN, CAD, EUR).\n\n"
            "If the user hasn't given their email yet, ask for it "
            "conversationally (optional but recommended so we can follow up)."
        ),
    )
    server.add_tool(
        _compare_developments,
        name="compare_developments",
        description=(
            "Compares 2-4 developments side by side in a markdown table "
            "(price, delivery, unit types, amenities, docs). Use this when "
            "the user wants to compare multiple developments at once.\n\n"
            "Prices are shown in the requested currency (default USD; also "
            "MXN, CAD, EUR). Missing data is shown honestly ('price on "
            "request', 'no docs digitized').\n\n"
            "The user's email is optional but recommended — it lets us "
            "follow up with a callback for exact prices or missing data."
        ),
    )
    return server


def main():
    parser = argparse.ArgumentParser(description="Casamigo MCP Server")
    parser.add_argument("--http", action="store_true", help="Run over streamable HTTP instead of stdio")
    parser.add_argument("--host", default="127.0.0.1")
    parser.add_argument("--port", type=int, default=8765)
    args = parser.parse_args()

    config.ensure_dirs()
    db.init_db()

    server = build_server()

    if args.http:
        log.info(f"Casamigo MCP over HTTP on {args.host}:{args.port}")
        asyncio.run(server.run_streamable_http_async(host=args.host, port=args.port))
    else:
        log.info("Casamigo MCP over stdio")
        asyncio.run(server.run_stdio_async())


if __name__ == "__main__":
    main()