#!/usr/bin/env python3
"""Build and ledger a safe City brochure refresh plan.

The default command is a dry run. It reads the canonical MCP snapshot (or a
fixture), normalized grounded research, and an exported Property Listings
array; then it writes a versioned package and records the run in the existing
MCP SQLite catalog. It does not call Webflow, create CMS records, or publish.

The Webflow adapter is deliberately separate so a later reviewed workflow can
inject Webflow MCP reads/writes and use the same package, field guard, and
rollback contract.
"""
from __future__ import annotations

import argparse
from datetime import datetime, timezone
from html import escape as html_escape
import json
from pathlib import Path
import re
import sqlite3
import sys
import unicodedata
from typing import Any, Mapping


REPO_ROOT = Path(__file__).resolve().parents[1]
MCP_ROOT = Path("/MCP")
PAGE_PACKAGE_START = "<!-- CITY_PACKAGE_JSON_START -->"
PAGE_PACKAGE_END = "<!-- CITY_PACKAGE_JSON_END -->"
if str(REPO_ROOT) not in sys.path:
    sys.path.insert(0, str(REPO_ROOT))
if MCP_ROOT.exists() and str(MCP_ROOT) not in sys.path:
    sys.path.insert(0, str(MCP_ROOT))

from webflow.city_brochure_package import (  # noqa: E402
    BrochurePolicy,
    DEFAULT_VIEW_ALL_URL,
    build_city_brochure_package,
)
from webflow.city_brochure_selector import SelectionPolicy  # noqa: E402
from webflow.city_brochure_webflow import (  # noqa: E402
    CITIES_COLLECTION_ID,
    CityBrochureLedger,
    SchemaResolutionError,
    build_city_field_payload,
    build_brochure_field_payload,
    city_refresh_lock,
    resolve_city_field_map,
    validate_city_field_payload_schema,
    )
from webflow.city_intelligence_mcp import (  # noqa: E402
    DEFAULT_MCP_DB,
    DEFAULT_NEWS_LOG,
    build_mcp_city_payload,
)
from webflow.city_research_gemini import (  # noqa: E402
    RESEARCH_PACKET_VERSION,
    normalize_city_research,
)


def _read_json(path: Path) -> Any:
    with path.open("r", encoding="utf-8") as handle:
        return json.load(handle)


def _write_json(path: Path, value: Any) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(
        json.dumps(value, ensure_ascii=False, indent=2, sort_keys=True) + "\n",
        encoding="utf-8",
    )


def embed_city_package(page_template: Path, page_output: Path, package: dict[str, Any]) -> None:
    """Write a complete city page by replacing its embedded data contract.

    The HTML/CSS/JS shell remains the reviewed template. The weekly package is
    embedded into that shell so the published page does not depend on a local
    JSON fetch, while the same template can still fall back to DATA_URL in
    local development before the first generated page exists.
    """
    template = page_template.read_text(encoding="utf-8")
    start = template.find(PAGE_PACKAGE_START)
    end = template.find(PAGE_PACKAGE_END, start + len(PAGE_PACKAGE_START))
    if start < 0 or end < 0 or end < start:
        raise ValueError(
            f"page template must contain {PAGE_PACKAGE_START} and {PAGE_PACKAGE_END}"
        )

    serialized = json.dumps(
        package,
        ensure_ascii=False,
        indent=2,
        sort_keys=True,
    ).replace("</", "<\\/")
    rendered = (
        template[:start]
        + PAGE_PACKAGE_START
        + "\n"
        + serialized
        + "\n"
        + template[end:]
    )
    city_value = package.get("city") or {}
    city_name = str(
        city_value.get("name") if isinstance(city_value, dict) else city_value
    ).strip() or "City"
    rendered = re.sub(
        r"<title>.*?</title>",
        f"<title>{html_escape(city_name)} / Cities — Casamigo</title>",
        rendered,
        count=1,
        flags=re.IGNORECASE | re.DOTALL,
    )
    description = html_escape(
        f"A current, evidence-led {city_name} real-estate market brief and selected development shortlist."
    )
    rendered = re.sub(
        r'<meta\s+name="description"\s+content=".*?">',
        f'<meta name="description" content="{description}">',
        rendered,
        count=1,
        flags=re.IGNORECASE | re.DOTALL,
    )
    city_slug = _slug(city_name)
    rendered = re.sub(
        r'const DATA_URL = ".*?";',
        f'const DATA_URL = "/REAIupdate/data/{city_slug}_city_brochure_package.json";',
        rendered,
        count=1,
    )
    rendered = rendered.replace(
        'JSON.parse(node?.textContent?.trim() || "null")',
        'JSON.parse((node?.textContent || "").replace(/<!--\\s*CITY_PACKAGE_JSON_(?:START|END)\\s*-->/g, "").trim() || "null")',
    )
    page_output.parent.mkdir(parents=True, exist_ok=True)
    page_output.write_text(rendered, encoding="utf-8")


def _slug(value: str) -> str:
    normalized = unicodedata.normalize("NFKD", value)
    normalized = normalized.encode("ascii", "ignore").decode("ascii")
    return re.sub(r"[^a-z0-9]+", "-", normalized.lower()).strip("-") or "city"


def _parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        description=(
            "Build a deterministic Casamigo City brochure package and record a dry-run ledger entry. "
            "This command never writes to Webflow or publishes a site."
        )
    )
    source = parser.add_mutually_exclusive_group(required=False)
    source.add_argument("--payload", type=Path, help="Structured MCP city payload JSON")
    source.add_argument("--mcp-city", help="Build the structured payload from the MCP SQLite catalog")
    parser.add_argument("--research", type=Path, help="Research packet JSON; normalized when needed")
    parser.add_argument("--related-collections", type=Path, help="Related Collections guide JSON array for this city")
    parser.add_argument("--listings", type=Path, required=True, help="Property Listings JSON array export")
    parser.add_argument("--previous-shortlist", type=Path, help="Previous successful shortlist JSON array")
    parser.add_argument(
        "--city",
        help="City name; also builds the MCP payload when --payload/--mcp-city is omitted",
    )
    parser.add_argument("--snapshot-id", help="Override the immutable snapshot key")
    parser.add_argument("--as-of", help="Snapshot timestamp")
    parser.add_argument("--source-cutoff", help="Research/source cutoff timestamp")
    parser.add_argument("--generated-at", help="Package generation timestamp")
    parser.add_argument("--now", help="Reference time used for freshness and news lookback")
    parser.add_argument("--mcp-db", type=Path, default=DEFAULT_MCP_DB)
    parser.add_argument("--news-log", type=Path, default=DEFAULT_NEWS_LOG)
    parser.add_argument("--news-days", type=int, default=30)
    parser.add_argument("--ledger-db", type=Path, help="SQLite database for brochure run history (defaults to --mcp-db)")
    parser.add_argument("--output", type=Path, help="Write the full brochure package JSON")
    parser.add_argument("--plan-output", type=Path, help="Write a compact dry-run plan JSON")
    parser.add_argument("--field-payload-output", type=Path, help="Write the schema-validated CI-only field payload JSON")
    parser.add_argument(
        "--page-template",
        type=Path,
        help="Reviewed full-page HTML template containing the city package markers",
    )
    parser.add_argument(
        "--page-output",
        type=Path,
        help="Write the generated full-page HTML with the current package embedded",
    )
    parser.add_argument("--schema", type=Path, help="Optional exported Cities collection schema JSON")
    parser.add_argument(
        "--city-item-id",
        help="Cities CMS item ID; unresolved:<city-slug> is used for local-only runs when omitted",
    )
    parser.add_argument("--collection-id", default=CITIES_COLLECTION_ID)
    parser.add_argument("--view-all-url", default=DEFAULT_VIEW_ALL_URL)
    parser.add_argument(
        "--view-all-url-scope",
        choices=("city_filtered", "unfiltered"),
        default="city_filtered",
        help="Whether the verified discovery URL is city-filtered or intentionally unfiltered",
    )
    parser.add_argument(
        "--listing-url-base",
        help="Verified Property Listing detail URL base used only when exported listings lack a public URL",
    )
    parser.add_argument(
        "--view-all-url-verified",
        action="store_true",
        help="Explicitly mark the discovery URL as verified; omitted means the release gate stays blocked",
    )
    parser.add_argument("--min-items", type=int, default=6)
    parser.add_argument("--max-items", type=int, default=8)
    parser.add_argument("--max-age-days", type=int, default=30)
    parser.add_argument("--max-per-neighborhood", type=int, default=2)
    parser.add_argument(
        "--allow-unverified-research",
        action="store_true",
        help="Build a draft package without requiring grounded research; never makes it publication-ready",
    )
    parser.add_argument(
        "--allow-reduced-shortlist",
        action="store_true",
        help="Allow a publication-ready page with fewer than the selector minimum when inventory is limited",
    )
    parser.add_argument("--run-id", help="Stable run identifier; defaults to a content-derived identifier")
    parser.add_argument(
        "--lock-dir",
        type=Path,
        default=Path("/tmp"),
        help="Directory for the per-city single-flight lock (default: /tmp)",
    )
    parser.add_argument(
        "--job-id",
        type=int,
        help="Optional existing MCP pipeline job to receive brochure stage/progress updates; no job is enqueued",
    )
    parser.add_argument("--trigger", default="manual", choices=("manual", "scheduled", "retry"))
    parser.add_argument("--fail-on-blocked", action="store_true", help="Return exit code 2 when release gates are blocked")
    return parser


def _load_payload(args: argparse.Namespace) -> dict[str, Any]:
    if args.payload:
        payload = _read_json(args.payload)
    else:
        mcp_city = args.mcp_city or args.city
        if not mcp_city:
            raise SystemExit("one of --payload, --mcp-city, or --city is required")
        payload = build_mcp_city_payload(
            mcp_city,
            db_path=args.mcp_db,
            news_path=args.news_log,
            now=args.now,
            news_days=args.news_days,
        )
    if not isinstance(payload, dict):
        raise SystemExit("--payload must contain a JSON object")
    return payload


def _load_research(args: argparse.Namespace, city: str) -> dict[str, Any]:
    if not args.research:
        return {}
    research = _read_json(args.research)
    if not isinstance(research, dict):
        raise SystemExit("--research must contain a JSON object")
    if research.get("research_packet_version") != RESEARCH_PACKET_VERSION:
        research = normalize_city_research(
            research,
            city_name=city,
            news_days=args.news_days,
        )
    return research


def _load_list(path: Path, label: str) -> list[dict[str, Any]]:
    value = _read_json(path)
    if not isinstance(value, list):
        raise SystemExit(f"{label} must contain a JSON array")
    return value


def _fail_closed_on_empty_shortlist(
    listings: list[dict[str, Any]],
    package: Mapping[str, Any],
    *,
    city: str,
) -> None:
    """Never replace a populated listing feed with an empty public shortlist.

    Property Listings are city-reference keyed.  If a caller supplies an
    unresolved (or wrong) Cities item id, the selector rejects every row with
    ``city_mismatch``.  ``--allow-reduced-shortlist`` is allowed to publish a
    smaller real shortlist, but it must not turn that identity/configuration
    error into an apparently valid empty package.  Refuse before writing the
    package, page, or ledger row so the previous public data remains intact.
    """
    if listings and not package.get("shortlist"):
        selection = package.get("selection") if isinstance(package.get("selection"), Mapping) else {}
        eligible_count = selection.get("eligible_count")
        raise SystemExit(
            f"{city}: non-empty listing export produced zero eligible shortlist items "
            f"(eligible_count={eligible_count}); refusing to overwrite the current package. "
            "Check --city-item-id and the Property Listings city reference."
        )


def _ledger_path(args: argparse.Namespace) -> Path:
    return args.ledger_db or args.mcp_db


def _load_previous_shortlist(
    args: argparse.Namespace,
    city: str,
) -> tuple[list[dict[str, Any]] | None, str]:
    """Prefer an explicit file, otherwise reuse the last successful shortlist."""
    if args.previous_shortlist:
        return _load_list(args.previous_shortlist, "--previous-shortlist"), "file"

    ledger_path = _ledger_path(args)
    ledger_path.parent.mkdir(parents=True, exist_ok=True)
    connection = sqlite3.connect(str(ledger_path), timeout=30)
    try:
        row = CityBrochureLedger(connection).latest_successful(_slug(city))
    finally:
        connection.close()
    if row and isinstance(row.get("shortlist"), list):
        return row["shortlist"], f"ledger:{row.get('run_id')}"
    return None, "none"


def _plan_freshness(package: Mapping[str, Any]) -> dict[str, Any]:
    """Expose the listing freshness gate in compact scheduled-run diagnostics."""
    selection = package.get("selection") if isinstance(package.get("selection"), Mapping) else {}
    policy = selection.get("policy") if isinstance(selection.get("policy"), Mapping) else {}
    rejected_reasons: dict[str, int] = {}
    for rejected in selection.get("rejected") or []:
        if not isinstance(rejected, Mapping):
            continue
        for reason in rejected.get("reasons") or []:
            if isinstance(reason, Mapping) and reason.get("code"):
                code = str(reason["code"])
                rejected_reasons[code] = rejected_reasons.get(code, 0) + 1
    selected_timestamps = [
        str(item.get("last_updated"))
        for item in package.get("shortlist") or []
        if isinstance(item, Mapping) and item.get("last_updated")
    ]
    return {
        "city_snapshot_state": (package.get("freshness") or {}).get("state")
        if isinstance(package.get("freshness"), Mapping)
        else None,
        "listing_guard_days": policy.get("max_age_days"),
        "listing_input_count": int(selection.get("eligible_count") or 0)
        + int(selection.get("rejected_count") or 0),
        "listing_eligible_count": selection.get("eligible_count"),
        "listing_rejected_count": selection.get("rejected_count"),
        "listing_rejected_freshness_expired": rejected_reasons.get("freshness_expired", 0),
        "listing_rejected_freshness_missing": rejected_reasons.get("freshness_missing", 0),
        "listing_rejected_freshness_future": rejected_reasons.get("freshness_future", 0),
        "selected_count": len(package.get("shortlist") or []),
        "oldest_selected_updated_at": min(selected_timestamps, default=None),
        "listing_gate_passed": bool(package.get("shortlist")) and not any(
            not isinstance(item, Mapping) or not item.get("last_updated")
            for item in package.get("shortlist") or []
        ),
    }


def _plan(
    package: dict[str, Any],
    *,
    run_id: str,
    args: argparse.Namespace,
    field_payload: dict[str, Any] | None,
    schema_error: str | None,
    ledger_state: str,
    previous_shortlist_source: str,
    page_generation: dict[str, Any] | None = None,
) -> dict[str, Any]:
    validation = package.get("validation") or {}
    return {
        "run_id": run_id,
        "mode": "dry_run",
        "webflow_write_performed": False,
        "site_id": "686dd0040aa32faae15482d1",
        "collection_id": args.collection_id,
        "city_item_id": args.city_item_id or f"unresolved:{_slug(str(package.get('city') or ''))}",
        "city": package.get("city"),
        "snapshot_id": package.get("snapshot_id"),
        "checksums": {
            "input": (package.get("metadata") or {}).get("input_snapshot_checksum"),
            "content": (package.get("metadata") or {}).get("generated_content_checksum"),
        },
        "shortlist": {
            "count": len(package.get("shortlist") or []),
            "ids": [row.get("property_listing_id") for row in package.get("shortlist") or []],
            "change_set": package.get("change_set") or {},
            "previous_source": previous_shortlist_source,
        },
        "shortlist_state": package.get("shortlist_state"),
        "eligible_count": (package.get("selection") or {}).get("eligible_count"),
        "freshness": _plan_freshness(package),
        "validation": validation,
        "schema_resolution": {
            "provided": bool(args.schema),
            "error": schema_error,
            "proposed_field_count": len(field_payload or {}),
            "field_slugs": sorted(field_payload or {}),
        },
        "page_generation": page_generation or {"state": "not_requested"},
        "ledger": {"state": ledger_state, "run_id": run_id},
        "next_action": (
            "resolve the live Cities field map before any Webflow write"
            if schema_error
            else "review the CI-only payload and explicitly approve a Webflow MCP item update"
        ),
    }


def _update_pipeline_job(job_id: int | None, *, stage: str, package: dict[str, Any], run_id: str, error: str | None = None) -> None:
    """Report progress to an already-created MCP job without claiming publication."""
    if job_id is None:
        return
    try:
        from mcp_server import job_service

        progress = {
            "city_brochure_run_id": run_id,
            "city_brochure_schema": package.get("schema_version"),
            "content_checksum": (package.get("metadata") or {}).get("generated_content_checksum"),
            "publication_ready": bool((package.get("validation") or {}).get("publication_ready")),
        }
        updated = job_service.update(job_id, stage=stage, progress=progress, error=error)
        if not updated:
            raise SystemExit(f"MCP pipeline job {job_id} was not found")
    except Exception as exc:
        raise SystemExit(f"could not update MCP pipeline job {job_id}: {exc}") from exc


def _run(args: argparse.Namespace, payload: dict[str, Any], city: str) -> int:
    city_item_id = args.city_item_id or f"unresolved:{_slug(city)}"
    research = _load_research(args, city)
    related_collections = _load_list(args.related_collections, "--related-collections") if args.related_collections else []
    listings = _load_list(args.listings, "--listings")
    previous, previous_shortlist_source = _load_previous_shortlist(args, city)

    policy = BrochurePolicy(
        view_all_url=args.view_all_url,
        view_all_url_verified=args.view_all_url_verified,
        view_all_url_scope=args.view_all_url_scope,
        selector=SelectionPolicy(
            min_items=args.min_items,
            max_items=args.max_items,
            max_age_days=args.max_age_days,
            max_per_neighborhood=args.max_per_neighborhood,
            public_url_base=args.listing_url_base,
            city_reference_ids={city.casefold(): city_item_id},
        ),
        require_grounded_research=not args.allow_unverified_research,
        allow_reduced_shortlist=args.allow_reduced_shortlist,
    )
    package = build_city_brochure_package(
        payload,
        research,
        listings,
        city_name=city,
        previous_shortlist=previous,
        snapshot_id=args.snapshot_id,
        as_of=args.as_of or args.now,
        source_cutoff=args.source_cutoff,
        generated_at=args.generated_at or datetime.now(timezone.utc).isoformat().replace("+00:00", "Z"),
        now=args.now,
        policy=policy,
        news_days=args.news_days,
        related_collections=related_collections,
    )
    try:
        _fail_closed_on_empty_shortlist(listings, package, city=city)
    except SystemExit as exc:
        # Preserve the release-gate diagnosis for the weekly monitor without
        # writing the candidate package over the last successful one.
        if args.plan_output:
            _write_json(
                args.plan_output,
                {
                    "mode": "blocked",
                    "city": city,
                    "city_item_id": city_item_id,
                    "weekly_status": "blocked",
                    "error": str(exc),
                    "validation": package.get("validation") or {},
                    "publication_ready": False,
                    "shortlist": {"count": len(package.get("shortlist") or [])},
                    "shortlist_state": package.get("shortlist_state"),
                    "eligible_count": (package.get("selection") or {}).get("eligible_count"),
                    "freshness": _plan_freshness(package),
                    "page_generation": {"state": "blocked", "reason": str(exc)},
                },
            )
        raise

    field_payload: dict[str, Any] | None = None
    schema_error: str | None = None
    if args.schema:
        try:
            schema = _read_json(args.schema)
            field_map = resolve_city_field_map(schema)
            field_payload = build_brochure_field_payload(package, field_map)
            validate_city_field_payload_schema(field_payload, schema)
        except (SchemaResolutionError, ValueError, TypeError) as exc:
            schema_error = str(exc)
    package_publication_ready = bool((package.get("validation") or {}).get("publication_ready"))
    if args.field_payload_output and (package_publication_ready or not args.fail_on_blocked):
        _write_json(args.field_payload_output, field_payload or {})
    if field_payload:
        package["approved_field_slugs"] = sorted(field_payload)

    if args.page_template and not args.page_output:
        raise SystemExit("--page-template requires --page-output")

    page_generation: dict[str, Any] = {"state": "not_requested"}
    if args.page_output:
        template_path = args.page_template or args.page_output
        if not package_publication_ready:
            page_generation = {
                "state": "blocked",
                "template": str(template_path),
                "output": str(args.page_output),
                "reason": "package validation is not publication-ready",
            }
        else:
            embed_city_package(template_path, args.page_output, package)
            page_generation = {
                "state": "generated",
                "template": str(template_path),
                "output": str(args.page_output),
                "embedded_snapshot_id": package.get("snapshot_id"),
            }

    content_checksum = (package.get("metadata") or {}).get("generated_content_checksum") or "unknown"
    run_id = args.run_id or f"{_slug(city)}-{content_checksum[:16]}"
    ledger_path = _ledger_path(args)
    ledger_path.parent.mkdir(parents=True, exist_ok=True)
    connection = sqlite3.connect(str(ledger_path), timeout=30)
    try:
        ledger = CityBrochureLedger(connection)
        existing = ledger.get_by_content_checksum(_slug(city), content_checksum)
        if existing:
            run_id = existing["run_id"]
            ledger_state = "unchanged"
            ledger_row = existing
        else:
            ledger_row = ledger.create_run(
                run_id=run_id,
                city_slug=_slug(city),
                city_item_id=city_item_id,
                trigger=args.trigger,
                package=package,
            )
            blocked = not bool((package.get("validation") or {}).get("publication_ready")) or bool(schema_error)
            ledger_state = "review_required" if blocked else "dry_run"
            error = schema_error
            if blocked and not error:
                error = "; ".join(
                    str(issue.get("message") or issue.get("code") or "")
                    for issue in package.get("validation", {}).get("issues", [])
                )
            ledger_row = ledger.update(
                run_id,
                status=ledger_state,
                stage="validation" if blocked else "dry_run",
                proposed_fields=field_payload or {},
                error=error,
            )
    finally:
        connection.close()

    plan = _plan(
        package,
        run_id=run_id,
        args=args,
        field_payload=field_payload,
        schema_error=schema_error,
        ledger_state=ledger_state,
        previous_shortlist_source=previous_shortlist_source,
        page_generation=page_generation,
    )
    plan["ledger"]["run_id"] = ledger_row.get("run_id") if ledger_row else run_id
    _update_pipeline_job(
        args.job_id,
        stage="city_brochure_review" if plan["validation"].get("publication_ready") is not True else "city_brochure_dry_run",
        package=package,
        run_id=run_id,
        error=schema_error or (
            "; ".join(str(issue.get("message") or issue.get("code") or "") for issue in plan["validation"].get("issues", []))
            if plan["validation"].get("publication_ready") is not True else None
        ),
    )
    if args.output and (package_publication_ready or not args.fail_on_blocked):
        _write_json(args.output, package)
    if args.plan_output:
        _write_json(args.plan_output, plan)
    if not args.output and not args.plan_output:
        print(json.dumps(plan, ensure_ascii=False, indent=2, sort_keys=True))
    if args.fail_on_blocked and (
        not package.get("validation", {}).get("publication_ready")
        or schema_error
        or page_generation.get("state") == "blocked"
    ):
        return 2
    return 0


def main(argv: list[str] | None = None) -> int:
    args = _parser().parse_args(argv)
    payload = _load_payload(args)
    city = str(args.city or payload.get("city_name") or payload.get("city") or "").strip()
    if not city:
        raise SystemExit("--city is required when the payload has no city_name")
    with city_refresh_lock(_slug(city), lock_dir=args.lock_dir):
        return _run(args, payload, city)


if __name__ == "__main__":
    raise SystemExit(main())
