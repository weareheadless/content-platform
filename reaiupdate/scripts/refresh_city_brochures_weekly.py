#!/usr/bin/env python3
"""Refresh every defined Webflow city brochure from fresh weekly research.

The Cities CMS collection is the source of truth for the city list. For each
city this job fetches current Property Listings rows, builds a fresh MCP
context, runs grounded Gemini/Google Search research, and writes the package,
plan, and generated HTML page. With ``--stage-locales`` it renders the page,
translates the rendered HTML, and stages ``html-content`` into both existing
Cities CMS locale variants. It never publishes an item or the site. A research,
freshness, rendering, or translation failure never falls back to an older
packet or silently reuses English as Spanish.
"""
from __future__ import annotations

import argparse
from collections.abc import Iterable, Mapping, Sequence
from datetime import datetime, timezone
import json
import os
from pathlib import Path
import re
import sys
import time
import unicodedata
from typing import Any

import requests

try:
    from dotenv import load_dotenv

    load_dotenv(Path(__file__).resolve().parents[1] / ".env")
except ImportError:  # pragma: no cover - the production venv includes python-dotenv
    pass


REPO_ROOT = Path(__file__).resolve().parents[1]
if str(REPO_ROOT.parent) not in sys.path:
    sys.path.insert(0, str(REPO_ROOT.parent))

from REAIupdate.scripts.refresh_city_brochure import main as refresh_city_main  # noqa: E402
from REAIupdate.webflow.city_intelligence_mcp import (  # noqa: E402
    DEFAULT_MCP_DB,
    DEFAULT_NEWS_LOG,
    build_mcp_city_payload,
)
from REAIupdate.webflow.city_brochure_localization import translate_html_fields  # noqa: E402
from REAIupdate.webflow.city_brochure_webflow import (  # noqa: E402
    SITE_ID,
)
from REAIupdate.scripts.push_city_brochure_html import (  # noqa: E402
    DEFAULT_BACKUP_ROOT,
    stage_city_html_locales,
)
from REAIupdate.webflow.city_research_gemini import (  # noqa: E402
    DEFAULT_MODEL,
    research_city_market,
    translate_text_batch_to_spanish,
)


WEBFLOW_API_BASE_URL = "https://api.webflow.com/v2"
DEFAULT_DATA_DIR = REPO_ROOT / "data"
DEFAULT_PAGE_TEMPLATE = REPO_ROOT / "templates" / "city_brochure_page.html"
DEFAULT_PAGE_DIR = Path("/CASAMIGO/personal")
DEFAULT_LISTING_URL_BASE = "https://www.casamigo.net/property"
DEFAULT_VIEW_ALL_URL = "https://www.casamigo.net/properties"
CITY_COLLECTION_ENV = "WEBFLOW_CITIES_COLLECTION_ID"
LISTINGS_COLLECTION_ENV = "WEBFLOW_PROPERTY_LISTINGS_COLLECTION_ID"
COLLECTIONS_COLLECTION_ID = "69f2705abe4293dbfe91e75b"
COLLECTIONS_URL_BASE = "https://www.casamigo.net/collections"
COLLECTIONS_URL_BASE_ES = "https://www.casamigo.net/es/collections"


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


def _read_json(path: Path) -> Any:
    with path.open("r", encoding="utf-8") as handle:
        return json.load(handle)


def _spanish_field_payload(
    english_fields: Mapping[str, Any],
    *,
    translator=translate_text_batch_to_spanish,
) -> dict[str, str]:
    """Translate the owned City Brief Rich Text fields, failing closed on gaps."""
    if not english_fields:
        raise ValueError("English City Brief field payload is empty")
    if any(not isinstance(value, str) for value in english_fields.values()):
        raise ValueError("City Brief localization accepts Rich Text string fields only")
    translated = translate_html_fields(english_fields, translator)
    if set(translated) != set(english_fields):
        raise ValueError("Spanish City Brief payload does not match the English field set")
    return translated


def _field_data(item: Mapping[str, Any]) -> dict[str, Any]:
    value = item.get("fieldData")
    return dict(value) if isinstance(value, Mapping) else {}


def _reference_id(value: Any) -> str:
    if isinstance(value, Mapping):
        return str(value.get("id") or value.get("_id") or "").strip()
    return str(value or "").strip()


class WebflowCmsSource:
    """Read-only Webflow CMS access used to assemble weekly city inputs."""

    def __init__(self, session: requests.Session, api_key: str) -> None:
        self.session = session
        self.session.headers.update(
            {
                "Authorization": f"Bearer {api_key}",
                "accept": "application/json",
                "api-version": "2.0.0",
            }
        )

    def get_collection(self, collection_id: str) -> dict[str, Any]:
        response = self.session.get(
            f"{WEBFLOW_API_BASE_URL}/collections/{collection_id}",
            timeout=60,
        )
        response.raise_for_status()
        value = response.json()
        if not isinstance(value, dict):
            raise RuntimeError(f"Webflow collection {collection_id} returned a non-object")
        return value

    def get_site(self, site_id: str) -> dict[str, Any]:
        response = self.session.get(
            f"{WEBFLOW_API_BASE_URL}/sites/{site_id}",
            timeout=60,
        )
        response.raise_for_status()
        value = response.json()
        if not isinstance(value, dict):
            raise RuntimeError(f"Webflow site {site_id} returned a non-object")
        return value

    def list_items(self, collection_id: str, locale_ids: Sequence[str] | None = None) -> list[dict[str, Any]]:
        items: list[dict[str, Any]] = []
        offset = 0
        while True:
            params: dict[str, Any] = {"limit": 100, "offset": offset}
            if locale_ids:
                params["cmsLocaleId"] = ",".join(locale_ids)
            response = self.session.get(
                f"{WEBFLOW_API_BASE_URL}/collections/{collection_id}/items",
                params=params,
                timeout=60,
            )
            response.raise_for_status()
            payload = response.json()
            batch = payload.get("items") if isinstance(payload, dict) else None
            if not isinstance(batch, list):
                raise RuntimeError(f"Webflow collection {collection_id} returned no items array")
            items.extend(item for item in batch if isinstance(item, dict))
            pagination = payload.get("pagination") if isinstance(payload, dict) else {}
            total = int((pagination or {}).get("total") or len(items))
            offset += len(batch)
            if not batch or offset >= total:
                return items


def _city_rows(items: Iterable[Mapping[str, Any]]) -> list[dict[str, Any]]:
    rows: list[dict[str, Any]] = []
    for item in items:
        # Archived Cities items are historical content, not scheduled refresh
        # targets. Never generate a fresh page and only discover at write time
        # that the CMS variant is intentionally archived.
        if item.get("isArchived") is True:
            continue
        fields = _field_data(item)
        name = str(fields.get("name") or item.get("name") or "").strip()
        item_id = str(item.get("id") or "").strip()
        if not name or not item_id:
            continue
        rows.append(
            {
                "id": item_id,
                "name": name,
                "slug": str(fields.get("slug") or _slug(name)).strip(),
                "field_data": fields,
            }
        )
    return rows


def _listing_city_id(item: Mapping[str, Any]) -> str:
    fields = _field_data(item)
    return _reference_id(fields.get("city-2") or fields.get("city"))


def _plain_text(value: Any, limit: int = 200) -> str:
    text = re.sub(r"<[^>]+>", " ", str(value or ""))
    text = re.sub(r"\s+", " ", text).strip()
    if len(text) <= limit:
        return text
    return f"{text[:limit].rsplit(' ', 1)[0]}…"


def _image_field(value: Any, key: str) -> str:
    return str((value or {}).get(key) or "").strip() if isinstance(value, Mapping) else ""


def _related_guides(
    items: Iterable[Mapping[str, Any]],
    *,
    city_item_id: str,
    en_locale: str,
    es_locale: str,
    limit: int = 4,
) -> list[dict[str, Any]]:
    """City-matched Collections guides, grouped to one record with both locales.

    The guide relationship is the explicit ``city`` reference on the Collections
    collection. No title or keyword matching is involved.
    """
    grouped: dict[str, dict[str, Any]] = {}
    for item in items:
        item_id = str(item.get("id") or "").strip()
        if not item_id or item.get("isArchived") is True or item.get("isDraft") is True:
            continue
        fields = _field_data(item)
        if _reference_id(fields.get("city")) != city_item_id:
            continue
        locale = str(item.get("cmsLocaleId") or "")
        label = "es" if locale == es_locale else ("en" if locale == en_locale else "")
        if not label:
            continue
        row = grouped.setdefault(item_id, {"id": item_id, "locales": {}, "published": None})
        row["locales"][label] = {
            "title": str(fields.get("name") or "").strip(),
            "slug": str(fields.get("slug") or "").strip(),
            "summary": _plain_text(fields.get("description")),
            "image_url": _image_field(fields.get("image"), "url"),
            "image_alt": _image_field(fields.get("image"), "alt"),
        }
        published = str(item.get("lastPublished") or "")
        if published and (row["published"] is None or published > row["published"]):
            row["published"] = published
    guides: list[dict[str, Any]] = []
    for row in sorted(grouped.values(), key=lambda value: value.get("published") or "", reverse=True):
        en = row["locales"].get("en") or {}
        es = row["locales"].get("es") or {}
        slug = en.get("slug") or es.get("slug")
        title_en = en.get("title") or es.get("title") or ""
        title_es = es.get("title") or en.get("title") or ""
        if not slug or not (title_en or title_es):
            continue
        guides.append(
            {
                "id": row["id"],
                "slug": slug,
                "title": {"en": title_en, "es": title_es},
                "summary": {
                    "en": en.get("summary") or es.get("summary") or "",
                    "es": es.get("summary") or en.get("summary") or "",
                },
                "image_url": en.get("image_url") or es.get("image_url") or "",
                "image_alt": {
                    "en": en.get("image_alt") or es.get("image_alt") or "",
                    "es": es.get("image_alt") or en.get("image_alt") or "",
                },
                "url": {"en": f"{COLLECTIONS_URL_BASE}/{slug}", "es": f"{COLLECTIONS_URL_BASE_ES}/{slug}"},
                "published_at": row.get("published") or "",
            }
        )
        if len(guides) >= limit:
            break
    return guides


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
        help="Explicitly refresh every item in the Webflow Cities collection.",
    )
    parser.add_argument("--data-dir", type=Path, default=DEFAULT_DATA_DIR)
    parser.add_argument("--page-template", type=Path, default=DEFAULT_PAGE_TEMPLATE)
    parser.add_argument("--page-dir", type=Path, default=DEFAULT_PAGE_DIR)
    parser.add_argument("--mcp-db", type=Path, default=DEFAULT_MCP_DB)
    parser.add_argument("--news-log", type=Path, default=DEFAULT_NEWS_LOG)
    parser.add_argument("--news-days", type=int, default=30)
    parser.add_argument("--research-model", default=DEFAULT_MODEL)
    parser.add_argument(
        "--stage-locales",
        action="store_true",
        help="Stage the full generated City html-content in existing English and Spanish CMS variants; never publish",
    )
    parser.add_argument(
        "--html-backup-dir",
        type=Path,
        default=DEFAULT_BACKUP_ROOT,
        help="Directory for first-run backups of each City's prior English and Spanish html-content",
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
    parser.add_argument("--max-age-days", type=int, default=30)
    parser.add_argument("--max-per-neighborhood", type=int, default=2)
    parser.add_argument("--fail-fast", action="store_true")
    parser.add_argument(
        "--run-summary-output",
        type=Path,
        help="Write a compact run summary JSON; defaults to data/city_brochure_weekly_run.json",
    )
    return parser


def _refresh_city(
    source: WebflowCmsSource,
    city: Mapping[str, Any],
    listing_items: list[dict[str, Any]],
    schema_path: Path,
    args: argparse.Namespace,
    run_now: str,
    *,
    cities_collection_id: str,
    collections_items: list[dict[str, Any]] | None = None,
    primary_cms_locale_id: str | None = None,
    spanish_cms_locale_id: str | None = None,
    staging_session: requests.Session | None = None,
    api_key: str | None = None,
) -> dict[str, Any]:
    name = str(city["name"])
    slug = str(city["slug"] or _slug(name))
    item_id = str(city["id"])
    data_dir = args.data_dir
    city_listings = [item for item in listing_items if _listing_city_id(item) == item_id]
    listings_path = data_dir / f"{slug}_property_listings_mcp.json"
    research_path = data_dir / f"{slug}_city_research.json"
    package_path = data_dir / f"{slug}_city_brochure_package.json"
    plan_path = data_dir / f"{slug}_city_brochure_plan.json"
    field_payload_path = data_dir / f"{slug}_city_brochure_field_payload.json"
    spanish_field_payload_path = data_dir / f"{slug}_city_brochure_field_payload_es.json"
    page_output = args.page_dir / f"{slug}.html"

    # An empty city-scoped feed is an identity/source failure, not a valid
    # reduced shortlist.  Do not let the weekly job replace a working package
    # (and therefore the homepage shortlist) with zero listings.
    if not city_listings:
        return {
            "city": name,
            "slug": slug,
            "city_item_id": item_id,
            "listing_count": 0,
            "status": "blocked",
            "publication_ready": False,
            "error": "no Property Listings matched the Cities item reference; existing package retained",
            "city_page_staging": {"state": "blocked", "published": False},
        }
    _write_json(listings_path, city_listings)
    related_path = data_dir / f"{slug}_related_collections.json"
    related_guides = _related_guides(
        collections_items or [],
        city_item_id=item_id,
        en_locale=primary_cms_locale_id or "",
        es_locale=spanish_cms_locale_id or "",
    )
    _write_json(related_path, related_guides)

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
    for attempt in range(attempts):
        try:
            research = research_city_market(
                name,
                neighborhoods,
                market_context=market_context,
                model=args.research_model,
                news_days=args.news_days,
            )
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

    refresh_args = [
        "--mcp-city",
        name,
        "--city-item-id",
        item_id,
        "--research",
        str(research_path),
        "--related-collections",
        str(related_path),
        "--listings",
        str(listings_path),
        "--schema",
        str(schema_path),
        "--output",
        str(package_path),
        "--plan-output",
        str(plan_path),
        "--field-payload-output",
        str(field_payload_path),
        "--view-all-url",
        DEFAULT_VIEW_ALL_URL,
        "--view-all-url-scope",
        "unfiltered",
        "--view-all-url-verified",
        "--allow-reduced-shortlist",
        "--listing-url-base",
        DEFAULT_LISTING_URL_BASE,
        "--page-template",
        str(args.page_template),
        "--page-output",
        str(page_output),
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
    exit_code = refresh_city_main(refresh_args)
    plan = _read_json(plan_path) if plan_path.exists() else {}
    result = {
        "city": name,
        "slug": slug,
        "city_item_id": item_id,
        "listing_count": len(city_listings),
        "related_collection_count": len(related_guides),
        "research_path": str(research_path),
        "research_status": research.get("research_status"),
        "research_source_count": research.get("source_count"),
        "research_grounding_source_count": research.get("grounding_source_count"),
        "package_path": str(package_path),
        "page_output": str(page_output),
        "refresh_exit_code": exit_code,
        "publication_ready": bool((plan.get("validation") or {}).get("publication_ready")),
        "page_generation": (plan.get("page_generation") or {}).get("state", "not_requested"),
        "shortlist_count": (plan.get("shortlist") or {}).get("count", 0),
        "shortlist_state": plan.get("shortlist_state"),
        "eligible_count": plan.get("eligible_count"),
    }
    if exit_code != 0 or not result["publication_ready"]:
        result["city_page_staging"] = {"state": "blocked", "published": False}
        return result

    if args.stage_locales:
        if not api_key or not primary_cms_locale_id or not spanish_cms_locale_id:
            raise RuntimeError("localized CMS staging was requested without both primary and Spanish CMS locale IDs")
        result["city_page_staging"] = stage_city_html_locales(
            city=name,
            city_item_id=item_id,
            page_path=page_output,
            collection_id=cities_collection_id,
            primary_cms_locale_id=primary_cms_locale_id,
            spanish_cms_locale_id=spanish_cms_locale_id,
            api_key=api_key,
            session=staging_session,
            backup_root=args.html_backup_dir,
            translator=lambda values: translate_text_batch_to_spanish(
                values,
                model=args.research_model,
            ),
        )
        plan["mode"] = "staged_full_page_locales"
        plan["webflow_write_performed"] = True
        plan["webflow_stage_performed"] = True
        plan["webflow_publish_performed"] = False
        plan["city_page_staging"] = result["city_page_staging"]
        plan["next_action"] = "review the staged English and Spanish html-content variants; publication remains separate"
        _write_json(plan_path, plan)
    else:
        result["city_page_staging"] = {"state": "not_requested", "published": False}
    return result


def main(argv: list[str] | None = None) -> int:
    args = _parser().parse_args(argv)
    api_key = os.getenv("WEBFLOW_API_KEY")
    cities_collection_id = os.getenv(CITY_COLLECTION_ENV)
    listings_collection_id = os.getenv(LISTINGS_COLLECTION_ENV)
    if not api_key or not cities_collection_id or not listings_collection_id:
        raise SystemExit(
            "WEBFLOW_API_KEY, WEBFLOW_CITIES_COLLECTION_ID, and "
            "WEBFLOW_PROPERTY_LISTINGS_COLLECTION_ID are required"
        )

    run_now = args.now or datetime.now(timezone.utc).isoformat().replace("+00:00", "Z")
    source = WebflowCmsSource(requests.Session(), api_key)
    site_data = source.get_site(SITE_ID)
    locales = site_data.get("locales") if isinstance(site_data.get("locales"), Mapping) else {}
    primary = locales.get("primary") if isinstance(locales, Mapping) else {}
    primary_cms_locale_id = str((primary or {}).get("cmsLocaleId") or "").strip()
    spanish_cms_locale_id = next(
        (
            str(locale.get("cmsLocaleId") or "").strip()
            for locale in (locales.get("secondary") or [])
            if isinstance(locale, Mapping)
            and str(locale.get("tag") or "").lower().startswith("es")
            and locale.get("cmsLocaleId")
        ),
        None,
    )
    if args.stage_locales and (not primary_cms_locale_id or not spanish_cms_locale_id):
        raise SystemExit("--stage-locales requires both primary and Spanish CMS locale IDs")
    city_collection = source.get_collection(cities_collection_id)
    schema_path = args.data_dir / "cities_schema_mcp.json"
    _write_json(schema_path, city_collection)
    city_items = source.list_items(cities_collection_id)
    archived_city_count = sum(1 for item in city_items if item.get("isArchived") is True)
    city_rows = _city_rows(city_items)
    listing_items = source.list_items(listings_collection_id)
    collections_items = (
        source.list_items(COLLECTIONS_COLLECTION_ID, [primary_cms_locale_id, spanish_cms_locale_id])
        if primary_cms_locale_id and spanish_cms_locale_id
        else []
    )

    requested = {str(value).strip().casefold() for value in args.city or [] if str(value).strip()}
    if requested:
        selected = [
            row
            for row in city_rows
            if str(row["name"]).casefold() in requested or str(row["slug"]).casefold() in requested
        ]
        missing = sorted(requested - {str(row["name"]).casefold() for row in selected} - {str(row["slug"]).casefold() for row in selected})
        if missing:
            raise SystemExit(f"defined Webflow cities not found: {', '.join(missing)}")
    else:
        selected = city_rows

    results: list[dict[str, Any]] = []
    for city in selected:
        try:
            results.append(_refresh_city(
                source,
                city,
                listing_items,
                schema_path,
                args,
                run_now,
                cities_collection_id=cities_collection_id,
                collections_items=collections_items,
                primary_cms_locale_id=primary_cms_locale_id,
                spanish_cms_locale_id=spanish_cms_locale_id,
                staging_session=source.session,
                api_key=api_key,
            ))
        except Exception as exc:  # keep all-city runs auditable and continue to the next city
            result = {
                "city": city["name"],
                "slug": city["slug"],
                "city_item_id": city["id"],
                "status": "failed",
                "error": str(exc),
            }
            results.append(result)
            if args.fail_fast:
                break

    summary_path = args.run_summary_output or args.data_dir / "city_brochure_weekly_run.json"
    summary = {
        "generated_at": run_now,
        "mode": "fresh_grounded_weekly_research",
        "cities_requested": [row["name"] for row in selected],
        "cities_processed": len(results),
        "archived_cities_skipped": archived_city_count,
        "results": results,
        "failed": [row for row in results if row.get("status") == "failed"],
        "blocked": [
            row for row in results
            if row.get("status") != "failed" and not row.get("publication_ready")
        ],
    }
    _write_json(summary_path, summary)
    print(json.dumps(summary, ensure_ascii=False, indent=2, sort_keys=True))
    return 2 if summary["failed"] or summary["blocked"] else 0


if __name__ == "__main__":
    raise SystemExit(main())
