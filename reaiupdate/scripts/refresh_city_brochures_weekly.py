#!/usr/bin/env python3
"""Refresh every tracked city brief from fresh weekly research.

MCP is the provider: the city list, the publishable listings and the market
context all come from the MCP catalog (``reaiupdate.mcp_city_source`` and
``build_mcp_city_payload``).  No tenant is read here.  Wix and Casamigo are
consumers of the research packet and the package this job writes:

* Wix city guides and the Susi blog read the research packet.
* Casamigo's market desk reads the city package.

A research or freshness failure never falls back to an older packet or
silently reuses English as Spanish.
"""
from __future__ import annotations

import argparse
from collections.abc import Mapping
from datetime import datetime, timezone
import json
import os
from pathlib import Path
import re
import signal
import sys
import tempfile
import time
import unicodedata
from typing import Any

try:
    from dotenv import load_dotenv

    load_dotenv(Path(__file__).resolve().parents[1] / ".env")
    # The research provider key belongs to the MCP service environment. Cron
    # does not load the shell profile, so without this fallback the DeepSeek
    # provider fails before the first city.
    load_dotenv(Path("/MCP/.env"), override=False)
except ImportError:  # pragma: no cover - the production venv includes python-dotenv
    pass


REPO_ROOT = Path(__file__).resolve().parents[1]
if str(REPO_ROOT.parent) not in sys.path:
    sys.path.insert(0, str(REPO_ROOT.parent))

from reaiupdate import mcp_city_source  # noqa: E402
from reaiupdate.scripts.refresh_city_brochure import main as refresh_city_main  # noqa: E402
from reaiupdate.webflow.city_intelligence_mcp import (  # noqa: E402
    DEFAULT_MCP_DB,
    DEFAULT_NEWS_LOG,
    build_mcp_city_payload,
)
from reaiupdate.webflow.city_research_gemini import (  # noqa: E402
    DEFAULT_MODEL,
)
from reaiupdate.webflow import city_research_deepseek  # noqa: E402
from reaiupdate.webflow.city_research_gemini import (  # noqa: E402
    research_city_market,
)


DEFAULT_DATA_DIR = REPO_ROOT / "data"
DEFAULT_LISTING_URL_BASE = "https://www.casamigo.net/property"
DEFAULT_VIEW_ALL_URL = "https://www.casamigo.net/properties"
MAX_LISTING_AGE_DAYS = 30


class CityRefreshBlocked(RuntimeError):
    """A city failed a release gate and must not replace its last good package."""


def _slug(value: str) -> str:
    normalized = unicodedata.normalize("NFKD", value)
    normalized = normalized.encode("ascii", "ignore").decode("ascii")
    return re.sub(r"[^a-z0-9]+", "-", normalized.casefold()).strip("-") or "city"


def _write_json(path: Path, value: Any) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(
        json.dumps(value, ensure_ascii=False, indent=2, sort_keys=True) + "\n",
        encoding="utf-8",
    )


def _utc_timestamp() -> str:
    return datetime.now(timezone.utc).isoformat().replace("+00:00", "Z")


def _exception_details(exc: BaseException) -> dict[str, str]:
    return {"name": type(exc).__name__, "message": str(exc)}


def _max_listing_age_days(value: str) -> int:
    try:
        days = int(value)
    except ValueError as exc:
        raise argparse.ArgumentTypeError("listing max age must be an integer from 1 to 30") from exc
    if not 1 <= days <= MAX_LISTING_AGE_DAYS:
        raise argparse.ArgumentTypeError("listing max age may be tightened but cannot exceed 30 days")
    return days


def _parse_timestamp(value: Any) -> datetime | None:
    if not value:
        return None
    try:
        parsed = datetime.fromisoformat(str(value).strip().replace("Z", "+00:00"))
    except ValueError:
        return None
    if parsed.tzinfo is None:
        parsed = parsed.replace(tzinfo=timezone.utc)
    return parsed.astimezone(timezone.utc)


def _listing_freshness(
    package: Mapping[str, Any],
    *,
    listing_count: int,
    max_age_days: int,
    now: str,
) -> tuple[dict[str, Any], list[str]]:
    """Summarize the listing gate and fail closed if a selected row is stale."""
    selection = package.get("selection") if isinstance(package.get("selection"), Mapping) else {}
    policy = selection.get("policy") if isinstance(selection.get("policy"), Mapping) else {}
    effective_guard = int(policy.get("max_age_days") or max_age_days)
    issues: list[str] = []
    if effective_guard > MAX_LISTING_AGE_DAYS:
        issues.append(f"listing freshness guard exceeds {MAX_LISTING_AGE_DAYS} days")

    reference = _parse_timestamp(now)
    selected = [row for row in package.get("shortlist") or [] if isinstance(row, Mapping)]
    selected_ages: list[tuple[str, float]] = []
    if listing_count > 0 and not selected:
        issues.append("no fresh Property Listings were eligible for the city shortlist")
    for row in selected:
        updated = _parse_timestamp(row.get("last_updated"))
        listing_id = str(row.get("property_listing_id") or row.get("property_slug") or "unknown")
        if updated is None:
            issues.append(f"selected listing {listing_id} has no valid freshness timestamp")
            continue
        age_days = (reference - updated).total_seconds() / 86400 if reference else 0.0
        selected_ages.append((str(row.get("last_updated")), age_days))
        if age_days > effective_guard:
            issues.append(f"selected listing {listing_id} is {age_days:.1f} days old (limit {effective_guard})")
        elif age_days < -1:
            issues.append(f"selected listing {listing_id} has a future freshness timestamp")

    rejected_reasons: dict[str, int] = {}
    for row in selection.get("rejected") or []:
        if not isinstance(row, Mapping):
            continue
        for reason in row.get("reasons") or []:
            if isinstance(reason, Mapping) and reason.get("code"):
                code = str(reason["code"])
                rejected_reasons[code] = rejected_reasons.get(code, 0) + 1

    freshness = {
        "city_snapshot_state": (package.get("freshness") or {}).get("state") if isinstance(package.get("freshness"), Mapping) else None,
        "listing_guard_days": effective_guard,
        "listing_input_count": listing_count,
        "listing_eligible_count": selection.get("eligible_count"),
        "listing_rejected_count": selection.get("rejected_count"),
        "listing_rejected_freshness_expired": rejected_reasons.get("freshness_expired", 0),
        "listing_rejected_freshness_missing": rejected_reasons.get("freshness_missing", 0),
        "listing_rejected_freshness_future": rejected_reasons.get("freshness_future", 0),
        "selected_count": len(selected),
        "oldest_selected_updated_at": min((value for value, _age in selected_ages), default=None),
        "oldest_selected_age_days": round(max((age for _value, age in selected_ages), default=0.0), 2) if selected_ages else None,
        "listing_gate_passed": not issues,
        "listing_gate_issues": issues,
    }
    return freshness, issues


def _read_json(path: Path) -> Any:
    with path.open("r", encoding="utf-8") as handle:
        return json.load(handle)


def _research_context(payload: Mapping[str, Any]) -> tuple[list[str], dict[str, Any]]:
    neighborhoods = [
        str(row.get("name")).strip()
        for row in payload.get("regions") or []
        if isinstance(row, Mapping) and row.get("name")
    ]
    city_update = next(
        (
            row
            for row in payload.get("weekly_updates") or []
            if isinstance(row, Mapping) and row.get("scope_type") == "city"
        ),
        None,
    )
    market_update = next(
        (
            row
            for row in payload.get("weekly_updates") or []
            if isinstance(row, Mapping)
            and str(row.get("scope_type") or "").lower() in {"market", "global"}
        ),
        None,
    )
    context = {
        "snapshot_date": payload.get("snapshot_date"),
        "source_cutoff": payload.get("source_cutoff"),
        "source_health": payload.get("source_health"),
        "macro": payload.get("macro"),
        "city_weekly_update": city_update,
        "market_weekly_update": market_update,
        "neighborhoods": neighborhoods,
        "recent_local_news": payload.get("news") or [],
        "recent_news_window_days": payload.get("news_window_days") or 30,
    }
    return neighborhoods, context


def _parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        description="Run fresh grounded weekly research and regenerate city brochure pages."
    )
    parser.add_argument(
        "--city",
        action="append",
        help="Refresh one city; repeat the flag for several cities. Defaults to every defined city.",
    )
    parser.add_argument(
        "--all-defined-cities",
        action="store_true",
        help="Explicitly refresh every tracked city in the MCP catalog.",
    )
    parser.add_argument("--data-dir", type=Path, default=DEFAULT_DATA_DIR)
    parser.add_argument("--mcp-db", type=Path, default=DEFAULT_MCP_DB)
    parser.add_argument("--news-log", type=Path, default=DEFAULT_NEWS_LOG)
    parser.add_argument("--news-days", type=int, default=30)
    parser.add_argument("--research-model", default=DEFAULT_MODEL)
    parser.add_argument(
        "--research-provider",
        choices=("gemini", "deepseek"),
        default=os.getenv("CITY_RESEARCH_PROVIDER", "gemini"),
        help="Grounded research provider (default: $CITY_RESEARCH_PROVIDER or gemini)",
    )
    parser.add_argument(
        "--research-retries",
        type=int,
        default=2,
        help="Maximum attempts per city's grounded Gemini research request",
    )
    parser.add_argument("--now", help="Shared UTC timestamp for the complete weekly run")
    parser.add_argument("--min-items", type=int, default=6)
    parser.add_argument("--max-items", type=int, default=8)
    parser.add_argument(
        "--max-age-days",
        type=_max_listing_age_days,
        default=MAX_LISTING_AGE_DAYS,
        help="Property Listing freshness limit in days (default 30; may be tightened, never raised)",
    )
    parser.add_argument("--max-per-neighborhood", type=int, default=2)
    parser.add_argument("--fail-fast", action="store_true")
    parser.add_argument(
        "--run-summary-output",
        type=Path,
        help="Write a compact run summary JSON; defaults to data/city_brochure_weekly_run.json",
    )
    return parser


def _refresh_city(
    city: Mapping[str, Any],
    city_listings: list[dict[str, Any]],
    args: argparse.Namespace,
    run_now: str,
) -> dict[str, Any]:
    name = str(city["name"])
    slug = str(city["slug"] or _slug(name))
    data_dir = args.data_dir
    listings_path = data_dir / f"{slug}_property_listings_mcp.json"
    research_path = data_dir / f"{slug}_city_research.json"
    package_path = data_dir / f"{slug}_city_brochure_package.json"
    plan_path = data_dir / f"{slug}_city_brochure_plan.json"

    # The provider returns only listings it can publish, so an empty feed is a
    # legitimate "no current inventory" state.  Write it for the audit trail.
    _write_json(listings_path, city_listings)

    payload = build_mcp_city_payload(
        name,
        db_path=args.mcp_db,
        news_path=args.news_log,
        now=run_now,
        news_days=args.news_days,
    )
    neighborhoods, market_context = _research_context(payload)
    research: dict[str, Any] | None = None
    attempts = max(1, args.research_retries)
    # DeepSeek returns canonical, citable sources and survives the Gemini
    # capacity spikes that skipped the weekly run twice in October.
    provider = str(getattr(args, "research_provider", "") or
                   os.getenv("CITY_RESEARCH_PROVIDER", "gemini")).casefold()
    # The exported research_city_market alias keeps the historical patch point
    # that tests (and operators overriding the call) rely on.
    research_fn = research_city_market if provider != "deepseek" else city_research_deepseek.research_city_market
    research_kwargs: dict[str, Any] = {
        "market_context": market_context,
        "news_days": args.news_days,
    }
    if provider != "deepseek":
        # The DeepSeek packet has its own model default; a Gemini model id
        # would be rejected by that provider.
        research_kwargs["model"] = args.research_model
    for attempt in range(attempts):
        try:
            research = research_fn(name, **research_kwargs) if provider != "deepseek" \
                else city_research_deepseek.research_city_market(
                    name, market_context=market_context, news_days=args.news_days)
            break
        except Exception:
            if attempt + 1 >= attempts:
                raise
            time.sleep(min(10, 2**attempt))
    if research is None:
        raise RuntimeError(f"fresh research for {name} returned no packet")
    if research.get("research_status") != "grounded":
        raise RuntimeError(
            f"fresh research for {name} was not grounded: {research.get('research_status') or 'unknown'}"
        )
    _write_json(research_path, research)

    with tempfile.TemporaryDirectory(prefix=f".{slug}-city-brochure-", dir=data_dir) as temporary_dir:
        temporary_root = Path(temporary_dir)
        temporary_package_path = temporary_root / package_path.name
        temporary_plan_path = temporary_root / plan_path.name
        refresh_args = [
            "--mcp-city",
            name,
            "--research",
            str(research_path),
            "--listings",
            str(listings_path),
            "--output",
            str(temporary_package_path),
            "--plan-output",
            str(temporary_plan_path),
            "--view-all-url",
            DEFAULT_VIEW_ALL_URL,
            "--view-all-url-scope",
            "unfiltered",
            "--view-all-url-verified",
            "--allow-reduced-shortlist",
            "--listing-url-base",
            DEFAULT_LISTING_URL_BASE,
            "--trigger",
            "scheduled",
            "--min-items",
            str(args.min_items),
            "--max-items",
            str(args.max_items),
            "--max-age-days",
            str(args.max_age_days),
            "--max-per-neighborhood",
            str(args.max_per_neighborhood),
            "--news-days",
            str(args.news_days),
            "--now",
            run_now,
            "--fail-on-blocked",
        ]
        try:
            exit_code = refresh_city_main(refresh_args)
        except (Exception, SystemExit) as exc:
            aborted_plan = _read_json(temporary_plan_path) if temporary_plan_path.exists() else {}
            if aborted_plan:
                aborted_plan["weekly_status"] = "blocked" if isinstance(exc, SystemExit) else "failed"
                _write_json(plan_path, aborted_plan)
                try:
                    exc.city_observability = {  # type: ignore[attr-defined]
                        "publication_ready": False,
                        "freshness": aborted_plan.get("freshness") or {
                            "listing_guard_days": args.max_age_days,
                            "listing_input_count": len(city_listings),
                            "listing_gate_passed": False,
                        },
                        "shortlist_count": (aborted_plan.get("shortlist") or {}).get("count", 0),
                        "eligible_count": aborted_plan.get("eligible_count"),
                    }
                except Exception:
                    pass
            raise
        plan = _read_json(temporary_plan_path) if temporary_plan_path.exists() else {}
        package = _read_json(temporary_package_path) if temporary_package_path.exists() else {}
        publication_ready = bool((plan.get("validation") or {}).get("publication_ready"))
        freshness = (
            _listing_freshness(
                package,
                listing_count=len(city_listings),
                max_age_days=args.max_age_days,
                now=run_now,
            )[0]
            if package
            else dict(plan.get("freshness") or {
                "listing_guard_days": args.max_age_days,
                "listing_input_count": len(city_listings),
                "listing_gate_passed": False,
            })
        )
        result = {
            "city": name,
            "slug": slug,
            "city_source": "mcp",
            "listing_count": len(city_listings),
            "research_path": str(research_path),
            "research_status": research.get("research_status"),
            "research_source_count": research.get("source_count"),
            "research_grounding_source_count": research.get("grounding_source_count"),
            "package_path": str(package_path),
            "refresh_exit_code": exit_code,
            "publication_ready": publication_ready,
            "shortlist_count": (plan.get("shortlist") or {}).get("count", 0),
            "shortlist_state": plan.get("shortlist_state"),
            "eligible_count": plan.get("eligible_count"),
            "freshness": freshness,
        }
        if exit_code != 0 or not publication_ready:
            result["status"] = "blocked"
            result["error"] = "; ".join(
                str(issue.get("message") or issue.get("code") or "")
                for issue in (plan.get("validation") or {}).get("issues", [])
                if isinstance(issue, Mapping)
            ) or f"city refresh release gate blocked (exit code {exit_code})"
            if plan:
                plan["weekly_status"] = "blocked"
                plan["freshness"] = freshness
                _write_json(plan_path, plan)
            return result

        _freshness, freshness_issues = _listing_freshness(
            package,
            listing_count=len(city_listings),
            max_age_days=args.max_age_days,
            now=run_now,
        )
        if freshness_issues:
            result.update(
                {
                    "status": "blocked",
                    "publication_ready": False,
                    "error": "; ".join(freshness_issues),
                }
            )
            plan["weekly_status"] = "blocked"
            plan["freshness"] = freshness
            _write_json(plan_path, plan)
            return result

        plan["freshness"] = freshness
        plan["weekly_status"] = "succeeded"
        result["status"] = "succeeded"

        # Keep the durable package as the last operation: blocked or failed
        # runs leave the previous successful package intact.
        _write_json(plan_path, plan)
        if not temporary_package_path.exists():
            raise RuntimeError("publication-ready city refresh did not produce a package")
        os.replace(temporary_package_path, package_path)
        # The Wix guides are synced by the launch wrapper from the research
        # packets; the research job does not call a consumer itself.
        result["wix_city_guide_sync"] = {"status": "skipped_not_requested"}
        return result


def main(argv: list[str] | None = None) -> int:
    args = _parser().parse_args(argv)
    run_now = args.now or _utc_timestamp()
    started_at = _utc_timestamp()
    summary_path = args.run_summary_output or args.data_dir / "city_brochure_weekly_run.json"
    requested_names = [str(value).strip() for value in args.city or [] if str(value).strip()]
    summary: dict[str, Any] = {
        "generated_at": run_now,
        "started_at": started_at,
        "completed_at": None,
        "completed": False,
        "completion_status": "running",
        "mode": "fresh_grounded_weekly_research",
        "publication_mode": "research_packages",
        "city_selection": "explicit" if requested_names else "tracked_cities",
        "cities_requested": requested_names,
        "cities_processed": 0,
        "results": [],
        "run_error": None,
    }

    def finish() -> int:
        summary["completed_at"] = _utc_timestamp()
        summary["completed"] = True
        results = summary.get("results") or []
        summary["cities_processed"] = sum(1 for row in results if row.get("started_at"))
        summary["failed"] = [row for row in results if row.get("status") == "failed"]
        summary["blocked"] = [row for row in results if row.get("status") == "blocked"]
        summary["not_started"] = [row for row in results if row.get("status") == "not_started"]
        summary["wix_city_guide_sync_failed"] = [
            row for row in results
            if (row.get("wix_city_guide_sync") or {}).get("status")
            in {"failed", "ambiguous"}
        ]
        summary["wix_city_guide_sync_skipped"] = [
            row for row in results
            if (row.get("wix_city_guide_sync") or {}).get("status") == "skipped_not_found"
        ]
        summary["status_counts"] = {
            status: sum(1 for row in results if row.get("status") == status)
            for status in ("published", "succeeded", "blocked", "failed", "not_started")
        }
        if summary.get("run_error"):
            summary["completion_status"] = "failed"
        elif (summary["failed"] or summary["blocked"] or summary["not_started"]
              or summary["wix_city_guide_sync_failed"]):
            summary["completion_status"] = "partial"
        else:
            summary["completion_status"] = "success"
        _write_json(summary_path, summary)
        print(json.dumps(summary, ensure_ascii=False, indent=2, sort_keys=True), flush=True)
        return 2 if (summary.get("run_error") or summary["failed"] or summary["blocked"]
                     or summary["wix_city_guide_sync_failed"]) else 0

    def handle_termination(signum, _frame) -> None:
        raise SystemExit(f"weekly city refresh interrupted by signal {signum}")

    def emit_city_event(result: Mapping[str, Any]) -> None:
        print(
            json.dumps(
                {
                    "event": "city_brochure_city",
                    "city": result.get("city"),
                    "status": result.get("status"),
                    "started_at": result.get("started_at"),
                    "completed_at": result.get("completed_at"),
                    "publication_ready": result.get("publication_ready"),
                    "freshness": result.get("freshness"),
                    "error": result.get("error"),
                    "exception": result.get("exception"),
                    "wix_city_guide_sync": result.get("wix_city_guide_sync"),
                },
                ensure_ascii=False,
                sort_keys=True,
            ),
            flush=True,
        )

    _write_json(summary_path, summary)
    run_stage = "configuration"
    signal.signal(signal.SIGTERM, handle_termination)
    signal.signal(signal.SIGINT, handle_termination)
    try:
        if args.max_age_days > MAX_LISTING_AGE_DAYS:
            raise SystemExit(f"listing freshness limit cannot exceed {MAX_LISTING_AGE_DAYS} days")
        run_stage = "cities"
        selected = mcp_city_source.list_cities(args.mcp_db, requested_names or None)
        if not selected:
            raise RuntimeError("weekly city selection is empty; refusing a false-success run")

        summary["cities_requested"] = [row["name"] for row in selected]
        summary["results"] = [
            {
                "city": row["name"],
                "slug": row["slug"],
                "city_source": "mcp",
                "status": "not_started",
                "started_at": None,
                "completed_at": None,
                "publication_ready": False,
                "freshness": {"listing_guard_days": args.max_age_days, "listing_gate_passed": None},
            }
            for row in selected
        ]
        _write_json(summary_path, summary)

        run_stage = "city_processing"
        for index, city in enumerate(selected):
            city_result = summary["results"][index]
            city_result["started_at"] = _utc_timestamp()
            city_result["status"] = "running"
            emit_city_event(city_result)
            try:
                listings = mcp_city_source.city_listings(
                    city["name"],
                    db_path=args.mcp_db,
                    now=run_now,
                    max_age_days=args.max_age_days,
                )
                refreshed = _refresh_city(city, listings, args, run_now)
            except (Exception, SystemExit) as exc:
                city_result.update(getattr(exc, "city_observability", {}) or {})
                city_result.update(
                    {
                        "status": "blocked" if isinstance(exc, (SystemExit, CityRefreshBlocked)) else "failed",
                        "error": str(exc),
                        "exception": _exception_details(exc),
                        "publication_ready": bool(city_result.get("publication_ready", False)),
                    }
                )
            else:
                city_result.update(refreshed)
                if city_result.get("status") in (None, "running"):
                    city_result["status"] = "succeeded" if city_result.get("publication_ready") else "blocked"
            city_result["completed_at"] = _utc_timestamp()
            emit_city_event(city_result)
            _write_json(summary_path, summary)
            if args.fail_fast and city_result["status"] in {"blocked", "failed"}:
                break

        return finish()
    except BaseException as exc:
        summary["run_error"] = {**_exception_details(exc), "stage": run_stage}
        summary["error"] = str(exc)
        for result in summary.get("results") or []:
            if result.get("status") == "running":
                result.update(
                    {
                        "status": "failed",
                        "error": str(exc),
                        "exception": _exception_details(exc),
                        "completed_at": _utc_timestamp(),
                    }
                )
        result_code = finish()
        if isinstance(exc, GeneratorExit):
            raise
        return result_code


if __name__ == "__main__":
    raise SystemExit(main())
