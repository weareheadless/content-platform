#!/usr/bin/env python3
"""Render a generated city page and stage it into both Cities CMS locales.

The Cities template owns the navbar and footer. This integration extracts the
hydrated middle ``<main>`` from the reviewed local page, stages it into the
matching English and Spanish Cities CMS variants, and verifies both staged
values. Staging is the default; an explicit ``--publish-item`` publishes only
those CMS variants, verifies both live values, and never publishes the whole
Webflow site.
"""
from __future__ import annotations

import argparse
from datetime import datetime, timezone
from html import escape as html_escape
import hashlib
import json
import os
from pathlib import Path
import re
import sys
import unicodedata
from typing import Any, Mapping
from urllib.parse import quote

import requests
from bs4 import BeautifulSoup

REPO_ROOT = Path(__file__).resolve().parents[1]
if str(REPO_ROOT.parent) not in sys.path:
    sys.path.insert(0, str(REPO_ROOT.parent))

from reaiupdate.webflow.city_brochure_localization import translate_html_fields  # noqa: E402
from reaiupdate.webflow.city_research_gemini import translate_text_batch_to_spanish  # noqa: E402

try:
    from dotenv import load_dotenv

    load_dotenv(Path(__file__).resolve().parents[1] / ".env")
except ImportError:  # pragma: no cover
    pass


API_BASE = "https://api.webflow.com/v2"
SITE_ID = "686dd0040aa32faae15482d1"
CITIES_COLLECTION_ID = "686dd0050aa32faae1548387"
DEFAULT_PAGE_ROOT = Path("/CASAMIGO/personal")
DEFAULT_BACKUP_ROOT = Path("/REAIupdate/data/webflow_html_backups")


def _slug(value: str) -> str:
    normalized = unicodedata.normalize("NFKD", value)
    normalized = normalized.encode("ascii", "ignore").decode("ascii")
    return re.sub(r"[^a-z0-9]+", "-", normalized.casefold()).strip("-") or "city"


def _text_values(value: Any) -> list[str]:
    if isinstance(value, list):
        values: list[str] = []
        for item in value:
            if isinstance(item, dict):
                item = item.get("text") or item.get("claim") or item.get("content")
            text = re.sub(r"\s+", " ", str(item or "")).strip()
            if text:
                values.append(text)
        return values
    if isinstance(value, str):
        items = re.findall(r"<li[^>]*>(.*?)</li>", value, flags=re.IGNORECASE | re.DOTALL)
        if items:
            return [re.sub(r"\s+", " ", re.sub(r"<[^>]+>", " ", item)).strip() for item in items]
        text = re.sub(r"<[^>]+>", " ", value)
        text = re.sub(r"\s+", " ", text).strip()
        return [text] if text else []
    return []


def build_webflow_manifest(package: dict[str, Any]) -> dict[str, Any]:
    """Return the small data bridge needed after Rich Text strips page scripts."""
    listing_keys = (
        "property_listing_id",
        "property_slug",
        "development_key",
        "development_name",
        "neighborhood",
        "price_usd_min",
        "price_usd_max",
        "pricing_on_request",
        "size_m2_min",
        "size_m2_max",
        "analyst_rating",
        "selection_score",
        "selection_rank",
        "last_updated",
        "public_url",
        "score_breakdown",
    )
    listings: list[dict[str, Any]] = []
    for listing in package.get("shortlist") or []:
        if not isinstance(listing, dict):
            continue
        listings.append(
            {
                key: listing[key]
                for key in listing_keys
                if key in listing and listing[key] is not None
            }
        )
    research = package.get("research") if isinstance(package.get("research"), dict) else {}
    fragments = package.get("force_fragments") if isinstance(package.get("force_fragments"), dict) else {}
    insights = {
        key: _text_values(research.get(key) or fragments.get(key))[:12]
        for key in ("tailwinds", "headwinds")
    }
    return {"version": 1, "listings": listings, "insights": insights}


def _headers(api_key: str) -> dict[str, str]:
    return {
        "Authorization": f"Bearer {api_key}",
        "api-version": "2.0.0",
        "Content-Type": "application/json",
        "Accept": "application/json",
    }


def _request(
    session: requests.Session,
    api_key: str,
    method: str,
    path: str,
    **kwargs: Any,
) -> dict[str, Any]:
    response = session.request(
        method,
        f"{API_BASE}{path}",
        headers=_headers(api_key),
        timeout=60,
        **kwargs,
    )
    response.raise_for_status()
    value = response.json() if response.content else {}
    if not isinstance(value, dict):
        raise RuntimeError(f"Webflow returned a non-object for {method} {path}")
    return value


def _render_middle(page_path: Path, *, locale: str = "en") -> tuple[str, str, dict[str, Any]]:
    try:
        from playwright.sync_api import sync_playwright
    except ImportError as exc:  # pragma: no cover
        raise RuntimeError("playwright is required to render the generated page") from exc

    page_url = page_path.resolve().as_uri()
    if locale.lower().startswith("es"):
        page_url += "?ci-locale=es-MX"
    with sync_playwright() as playwright:
        browser = playwright.chromium.launch(headless=True)
        try:
            page = browser.new_page()
            page.goto(page_url, wait_until="load", timeout=120_000)
            page.wait_for_function(
                "document.querySelector('#city-shell')?.getAttribute('aria-busy') === 'false'",
                timeout=120_000,
            )
            city = page.title().split(" / Cities", 1)[0].strip()
            main_html = page.locator("main").inner_html().strip()
            package = {}
            package_node = page.locator("#city-package-data")
            if package_node.count():
                raw_package = (package_node.text_content() or "").strip()
                raw_package = re.sub(
                    r"<!--\s*CITY_PACKAGE_JSON_(?:START|END)\s*-->",
                    "",
                    raw_package,
                ).strip()
                try:
                    parsed_package = json.loads(raw_package)
                    if isinstance(parsed_package, dict):
                        package = parsed_package
                except json.JSONDecodeError:
                    package = {}
            if not city or not main_html:
                raise RuntimeError(f"generated page did not render a city middle: {page_path}")
            if "Loading the selected properties" in main_html:
                raise RuntimeError(f"generated page still contains loading placeholders: {page_path}")
            return city, main_html, package
        finally:
            browser.close()


def _prepare_cms_main_html(main_html: str) -> str:
    """Remove local-page-only controls whose JavaScript is not in CMS Rich Text."""
    soup = BeautifulSoup(main_html, "html.parser")
    for node in soup.select("button[data-quick-view], button[data-save-id], [data-insight-view]"):
        node.decompose()
    # These dialogs are controlled by the local page's bottom-of-body script,
    # which is intentionally not copied into a Rich Text field.
    for node in soup.find_all("dialog"):
        node.decompose()
    for node in soup.find_all("script"):
        node.decompose()
    return str(soup)


def _cms_html(city: str, main_html: str, package: Mapping[str, Any], *, locale: str) -> str:
    manifest = html_escape(
        json.dumps(build_webflow_manifest(dict(package)), ensure_ascii=False, separators=(",", ":")),
        quote=True,
    )
    language = "es" if locale.lower().startswith("es") else "en"
    return (
        f'<div class="ci-generated-city-html" lang="{language}" data-city="{html_escape(city, quote=True)}" data-ci-manifest="{manifest}">\n'
        f"{main_html}\n"
        "</div>"
    )


def _localize_to_spanish(values):
    """Spanish written in a Mexican advisor's voice, not a literal translation."""
    return translate_text_batch_to_spanish(values, localize=True)


def _localized_cms_html(
    city: str,
    main_html: str,
    package: Mapping[str, Any],
    *,
    locale: str,
    translator=_localize_to_spanish,
) -> str:
    localized_middle = _prepare_cms_main_html(main_html)
    language = "es" if locale.lower().startswith("es") else "en"
    if language == "es":
        localized_middle = translate_html_fields(
            {"city-main": localized_middle},
            translator,
        )["city-main"]
    return _cms_html(city, localized_middle, package, locale=language)


def stage_city_html_locales(
    *,
    city: str,
    city_item_id: str,
    page_path: Path,
    collection_id: str = CITIES_COLLECTION_ID,
    primary_cms_locale_id: str,
    spanish_cms_locale_id: str,
    api_key: str | None = None,
    session: requests.Session | None = None,
    backup_root: Path = DEFAULT_BACKUP_ROOT,
    translator=_localize_to_spanish,
    include_archived: bool = False,
    publish: bool = False,
) -> dict[str, Any]:
    """Render and stage the generated City page into the existing EN/ES CMS variants.

    The English page shell is rendered once, translated for Spanish while
    preserving its markup and link destinations, then read back from both CMS
    locale variants. When ``publish`` is true, only this City item's existing
    English and Spanish locale variants are published and verified live.
    """
    resolved_api_key = api_key or os.getenv("WEBFLOW_API_KEY")
    if not resolved_api_key:
        raise RuntimeError("WEBFLOW_API_KEY is required to stage City page locales")
    if not primary_cms_locale_id or not spanish_cms_locale_id:
        raise RuntimeError("both primary and Spanish CMS locale IDs are required")

    rendered_city, main_html, package = _render_middle(Path(page_path), locale="en")
    if rendered_city.casefold() != city.casefold():
        raise RuntimeError(f"rendered page city {rendered_city!r} does not match requested city {city!r}")
    spanish_city, spanish_main_html, spanish_package = _render_middle(Path(page_path), locale="es-MX")
    if spanish_city.casefold() != city.casefold():
        raise RuntimeError(f"Spanish render city {spanish_city!r} does not match requested city {city!r}")
    contents = {
        "en": _localized_cms_html(rendered_city, main_html, package, locale="en"),
        "es": _localized_cms_html(
            spanish_city,
            spanish_main_html,
            spanish_package,
            locale="es",
            translator=translator,
        ),
    }

    client = session or requests.Session()
    item_path = f"/collections/{collection_id}/items/{quote(city_item_id, safe='')}"
    item_live_path = item_path + "/live"
    locale_ids = {"en": primary_cms_locale_id, "es": spanish_cms_locale_id}
    before: dict[str, dict[str, Any]] = {}
    before_live: dict[str, dict[str, Any]] = {}
    for locale, locale_id in locale_ids.items():
        item = _request(client, resolved_api_key, "GET", item_path, params={"cmsLocaleId": locale_id})
        fields = item.get("fieldData") if isinstance(item.get("fieldData"), dict) else {}
        item_name = str(fields.get("name") or "").strip()
        if item_name.casefold() != city.casefold():
            raise RuntimeError(f"Cities locale item {city_item_id}/{locale} is {item_name!r}, not {city!r}")
        if item.get("isArchived") and not include_archived:
            raise RuntimeError(f"Cities locale item {city_item_id}/{locale} is archived")
        before[locale] = {"item": item, "html": fields.get("html-content")}
        if publish:
            live = _request(
                client, resolved_api_key, "GET", item_live_path,
                params={"cmsLocaleId": locale_id},
            )
            live_fields = live.get("fieldData") if isinstance(live.get("fieldData"), dict) else {}
            live_name = str(live_fields.get("name") or "").strip()
            if live_name.casefold() != city.casefold():
                raise RuntimeError(
                    f"live Cities locale item {city_item_id}/{locale} is {live_name!r}, not {city!r}"
                )
            if live.get("isArchived") and not include_archived:
                raise RuntimeError(f"live Cities locale item {city_item_id}/{locale} is archived")
            before_live[locale] = {"item": live, "html": live_fields.get("html-content")}

    if publish:
        # Webflow publishes a CMS item/locale, not one field. Avoid accidentally
        # publishing unrelated editor changes that were already staged.
        other_pending: dict[str, list[str]] = {}
        for locale in locale_ids:
            draft_fields = before[locale]["item"].get("fieldData") or {}
            live_fields = before_live[locale]["item"].get("fieldData") or {}
            changed = sorted(
                key for key in set(draft_fields) | set(live_fields)
                if key != "html-content" and draft_fields.get(key) != live_fields.get(key)
            )
            if changed:
                other_pending[locale] = changed
        if other_pending:
            raise RuntimeError(
                "refusing City publication because unrelated locale fields have "
                f"unpublished changes: {other_pending}"
            )

    backup_root.mkdir(parents=True, exist_ok=True)
    slug = _slug(city)
    backup_paths: dict[str, str] = {}
    for locale in ("en", "es"):
        backup_path = backup_root / f"{slug}_html_content_backup_{locale}.json"
        if not backup_path.exists():
            backup_path.write_text(
                json.dumps(
                    {
                        "captured_at": datetime.now(timezone.utc).isoformat().replace("+00:00", "Z"),
                        "site_id": SITE_ID,
                        "collection_id": collection_id,
                        "item_id": city_item_id,
                        "city": city,
                        "locale": locale,
                        "cms_locale_id": locale_ids[locale],
                        "html_content": before[locale]["html"],
                        "live_html_content": before_live.get(locale, {}).get("html"),
                    },
                    ensure_ascii=False,
                    indent=2,
                )
                + "\n",
                encoding="utf-8",
            )
        backup_paths[locale] = str(backup_path)

    patched: list[str] = []
    staged: dict[str, Any] = {}
    publish_attempted = False
    try:
        for locale in ("en", "es"):
            locale_id = locale_ids[locale]
            # Include a locale in rollback coverage before issuing PATCH: a
            # timeout can leave the remote outcome unknown even if no response
            # reached this process.
            patched.append(locale)
            _request(
                client,
                resolved_api_key,
                "PATCH",
                item_path,
                json={"cmsLocaleId": locale_id, "fieldData": {"html-content": contents[locale]}},
            )
            verification = _request(
                client,
                resolved_api_key,
                "GET",
                item_path,
                params={"cmsLocaleId": locale_id},
            )
            readback = (verification.get("fieldData") or {}).get("html-content")
            if readback != contents[locale]:
                raise RuntimeError(f"staged {locale} html-content did not match generated City page")
            staged[locale] = {
                "cms_locale_id": locale_id,
                "staged": True,
                "html_chars": len(contents[locale]),
                "html_sha256": hashlib.sha256(contents[locale].encode("utf-8")).hexdigest(),
                "last_updated": verification.get("lastUpdated"),
            }

        if publish:
            publish_attempted = True
            _request(
                client,
                resolved_api_key,
                "POST",
                f"/collections/{collection_id}/items/publish",
                json={"items": [{"id": city_item_id, "cmsLocaleIds": [primary_cms_locale_id, spanish_cms_locale_id]}]},
            )
            for locale, locale_id in locale_ids.items():
                live = _request(
                    client,
                    resolved_api_key,
                    "GET",
                    item_live_path,
                    params={"cmsLocaleId": locale_id},
                )
                live_html = (live.get("fieldData") or {}).get("html-content")
                live_hash = hashlib.sha256(str(live_html or "").encode("utf-8")).hexdigest()
                if live_hash != staged[locale]["html_sha256"]:
                    raise RuntimeError(f"published {locale} City html-content did not match the staged version")
                staged[locale]["live_verified"] = True
    except Exception as exc:
        rollback_errors: list[str] = []
        if publish_attempted:
            live_restore_staged = True
            # Restore the previously live HTML first, publish that known
            # state, then restore any pre-existing draft-only HTML edits.
            for locale in reversed(patched):
                try:
                    old_live_html = before_live[locale]["html"]
                    _request(
                        client,
                        resolved_api_key,
                        "PATCH",
                        item_path,
                        json={"cmsLocaleId": locale_ids[locale],
                              "fieldData": {"html-content": old_live_html}},
                    )
                    restored = _request(
                        client,
                        resolved_api_key,
                        "GET",
                        item_path,
                        params={"cmsLocaleId": locale_ids[locale]},
                    )
                    if (restored.get("fieldData") or {}).get("html-content") != old_live_html:
                        raise RuntimeError(f"{locale} live HTML rollback staging did not verify")
                except Exception as rollback_exc:
                    live_restore_staged = False
                    rollback_errors.append(f"{locale} live rollback staging: {rollback_exc}")
            if live_restore_staged:
                try:
                    _request(
                        client,
                        resolved_api_key,
                        "POST",
                        f"/collections/{collection_id}/items/publish",
                        json={"items": [{"id": city_item_id, "cmsLocaleIds": [primary_cms_locale_id, spanish_cms_locale_id]}]},
                    )
                except Exception as rollback_exc:
                    rollback_errors.append(f"live publication rollback: {rollback_exc}")
                else:
                    for locale, locale_id in locale_ids.items():
                        try:
                            live = _request(
                                client,
                                resolved_api_key,
                                "GET",
                                item_live_path,
                                params={"cmsLocaleId": locale_id},
                            )
                            live_html = (live.get("fieldData") or {}).get("html-content")
                            if live_html != before_live[locale]["html"]:
                                raise RuntimeError(f"{locale} live html-content rollback did not verify")
                        except Exception as rollback_exc:
                            rollback_errors.append(f"{locale} live verification rollback: {rollback_exc}")
            # If the old draft contained intentional HTML edits not yet live,
            # put those draft values back after the old live version is restored.
            for locale in reversed(patched):
                if before[locale]["html"] == before_live[locale]["html"]:
                    continue
                try:
                    _request(
                        client, resolved_api_key, "PATCH", item_path,
                        json={"cmsLocaleId": locale_ids[locale],
                              "fieldData": {"html-content": before[locale]["html"]}},
                    )
                    restored = _request(
                        client, resolved_api_key, "GET", item_path,
                        params={"cmsLocaleId": locale_ids[locale]},
                    )
                    if (restored.get("fieldData") or {}).get("html-content") != before[locale]["html"]:
                        raise RuntimeError(f"{locale} previous draft HTML did not verify")
                except Exception as rollback_exc:
                    rollback_errors.append(f"{locale} previous draft: {rollback_exc}")
        else:
            for locale in reversed(patched):
                try:
                    _request(
                        client,
                        resolved_api_key,
                        "PATCH",
                        item_path,
                        json={"cmsLocaleId": locale_ids[locale], "fieldData": {"html-content": before[locale]["html"]}},
                    )
                    restored = _request(
                        client,
                        resolved_api_key,
                        "GET",
                        item_path,
                        params={"cmsLocaleId": locale_ids[locale]},
                    )
                    if (restored.get("fieldData") or {}).get("html-content") != before[locale]["html"]:
                        raise RuntimeError(f"{locale} staged html-content rollback did not verify")
                except Exception as rollback_exc:
                    rollback_errors.append(f"{locale}: {rollback_exc}")
        suffix = f"; rollback errors: {rollback_errors}" if rollback_errors else "; staged variants were restored"
        raise RuntimeError(f"City page locale staging failed: {exc}{suffix}") from exc

    return {
        "city": rendered_city,
        "city_item_id": city_item_id,
        "status": "published" if publish else "staged",
        "locales": staged,
        "backup_paths": backup_paths,
        "published_item": publish,
        "site_published": False,
        "published_at": datetime.now(timezone.utc).isoformat().replace("+00:00", "Z") if publish else None,
    }


def _parse_args() -> argparse.Namespace:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--city", required=True, help="City name, e.g. Tulum")
    parser.add_argument("--city-item-id", required=True, help="Cities CMS item ID")
    parser.add_argument(
        "--page",
        type=Path,
        help="Generated local city page; defaults to /CASAMIGO/personal/<slug>.html",
    )
    parser.add_argument("--backup-dir", type=Path, default=DEFAULT_BACKUP_ROOT)
    parser.add_argument("--publish-item", action="store_true", help="Publish and verify the two staged City CMS locale variants (never publishes the site)")
    parser.add_argument("--no-publish", action="store_true", help="Compatibility flag; staging is now the default")
    parser.add_argument(
        "--include-archived",
        action="store_true",
        help="Allow an archived CMS item to be staged; archived items are never unarchived automatically",
    )
    return parser.parse_args()


def main() -> int:
    args = _parse_args()
    api_key = os.getenv("WEBFLOW_API_KEY")
    if not api_key:
        raise SystemExit("WEBFLOW_API_KEY is required")

    if args.publish_item and args.no_publish:
        raise SystemExit("--publish-item and --no-publish cannot be used together")
    site = _request(requests.Session(), api_key, "GET", f"/sites/{SITE_ID}")
    locales = site.get("locales") if isinstance(site.get("locales"), dict) else {}
    primary = locales.get("primary") if isinstance(locales, dict) else {}
    primary_id = str((primary or {}).get("cmsLocaleId") or "").strip()
    spanish_id = next(
        (
            str(locale.get("cmsLocaleId") or "").strip()
            for locale in (locales.get("secondary") or [])
            if isinstance(locale, dict)
            and str(locale.get("tag") or "").lower().startswith("es")
            and locale.get("cmsLocaleId")
        ),
        None,
    )
    if not primary_id or not spanish_id:
        raise SystemExit("The City page migration requires primary and Spanish CMS locale IDs")
    slug = _slug(args.city)
    page_path = args.page or DEFAULT_PAGE_ROOT / f"{slug}.html"
    session = requests.Session()
    staged = stage_city_html_locales(
        city=args.city,
        city_item_id=args.city_item_id,
        page_path=page_path,
        primary_cms_locale_id=primary_id,
        spanish_cms_locale_id=spanish_id,
        api_key=api_key,
        session=session,
        backup_root=args.backup_dir,
        include_archived=args.include_archived,
        publish=args.publish_item and not args.no_publish,
    )
    print(json.dumps(staged, ensure_ascii=False, indent=2))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
