"""Safe Webflow boundary for the one-item City brochure publication.

Only an existing Cities CMS item may be touched here.  The adapter resolves
the live schema before building a payload, rejects protected and unknown
fields, stages the complete field diff, publishes the City item only, and
verifies the live response.  It never creates child CMS records or publishes
the whole site.
"""
from __future__ import annotations

from contextlib import contextmanager
from datetime import datetime, timezone
import fcntl
import json
import os
from pathlib import Path
import sqlite3
import time
from typing import Any, Mapping, Protocol
from urllib.parse import urlparse

import requests


SITE_ID = "686dd0040aa32faae15482d1"
CITIES_COLLECTION_ID = "686dd0050aa32faae1548387"
PLAYA_CITY_ITEM_ID = "687fb1c1cf874c5eb88b8d2f"
API_BASE = "https://api.webflow.com/v2"
PROTECTED_FIELDS = frozenset({"html-content", "html_content", "name", "slug", "city-page-enabled", "current-snapshot"})

CITY_FIELD_ALIASES: dict[str, tuple[str, ...]] = {
    "market_state": ("ci-market-state",),
    "freshness_state": ("ci-freshness-state",),
    "snapshot_timestamp": ("ci-snapshot-timestamp",),
    "source_cutoff": ("ci-source-cutoff",),
    "confidence_score": ("ci-confidence-score",),
    "median_price_sqm": ("ci-median-price-per-sqm",),
    "units_available": ("ci-available-units",),
    "total_tracked_units": ("ci-total-units",),
    "active_developments": ("ci-active-developments",),
    "market_summary": ("ci-market-summary",),
    "investment_position": ("ci-investment-position",),
    "deep_market_context": ("ci-deep-market-context",),
    "regulatory_outlook": ("ci-regulatory-outlook",),
    "methodology": ("ci-methodology",),
    "tailwinds": ("ci-tailwinds",),
    "headwinds": ("ci-headwinds",),
    "source_health": ("ci-source-health",),
    "neighborhood_brochure": ("ci-neighborhood-brochure",),
    "investor_shortlist": ("ci-investor-shortlist",),
    "evidence_ledger": ("ci-evidence-ledger",),
    "refresh_label": ("ci-refresh-label",),
    "shortlist_count": ("ci-shortlist-count",),
    "view_all_url": ("ci-view-all-url",),
    "generation_version": ("ci-generation-version",),
}
REQUIRED_BROCHURE_LOGICAL_FIELDS = frozenset(
    {"neighborhood_brochure", "investor_shortlist", "evidence_ledger"}
)


class WebflowTransport(Protocol):
    def get_collection_schema(self, collection_id: str) -> Mapping[str, Any]: ...
    def get_item(
        self, collection_id: str, item_id: str, *, live: bool = False, cms_locale_id: str | None = None
    ) -> Mapping[str, Any]: ...
    def patch_item(
        self,
        collection_id: str,
        item_id: str,
        field_data: Mapping[str, Any],
        *,
        cms_locale_id: str | None = None,
        is_draft: bool | None = True,
        is_archived: bool | None = False,
    ) -> Mapping[str, Any]: ...
    def publish_item(self, collection_id: str, item_id: str) -> Mapping[str, Any]: ...
    def verify_public_url(self, url: str, expected_tokens: tuple[str, ...]) -> Mapping[str, Any]: ...


class SchemaResolutionError(ValueError):
    pass


class PublicationError(RuntimeError):
    def __init__(self, message: str, *, rollback_attempted: bool = False, rollback_error: str | None = None):
        self.rollback_attempted = rollback_attempted
        self.rollback_error = rollback_error
        suffix = f"; rollback_error={rollback_error}" if rollback_error else ""
        super().__init__(f"{message}{suffix}")


def _now() -> str:
    return datetime.now(timezone.utc).isoformat()


def _json(value: Any) -> str:
    return json.dumps(value, ensure_ascii=True, sort_keys=True, separators=(",", ":"), default=str)


def _decode(value: Any) -> Any:
    if value in (None, ""):
        return None
    if isinstance(value, (dict, list)):
        return value
    try:
        return json.loads(value)
    except (TypeError, ValueError):
        return value


def _field_data(item: Mapping[str, Any] | None) -> dict[str, Any]:
    if not item:
        return {}
    data = item.get("fieldData")
    return dict(data) if isinstance(data, Mapping) else {}


def _schema_fields(schema: Mapping[str, Any]) -> list[Mapping[str, Any]]:
    fields = schema.get("fields")
    return [field for field in fields if isinstance(field, Mapping)] if isinstance(fields, list) else []


def _normalized(value: Any) -> str:
    return "".join(character for character in str(value or "").lower() if character.isalnum())


def resolve_city_field_map(
    schema: Mapping[str, Any],
    *,
    required_logical_fields: set[str] | frozenset[str] | None = None,
) -> dict[str, str]:
    """Resolve logical brochure fields against a live collection schema."""
    available: dict[str, str] = {}
    for field in _schema_fields(schema):
        slug = field.get("slug") or field.get("key")
        if not slug:
            continue
        available[_normalized(slug)] = str(slug)
        display = field.get("displayName") or field.get("name")
        if display:
            available[_normalized(display)] = str(slug)

    resolved: dict[str, str] = {}
    required = (
        set(REQUIRED_BROCHURE_LOGICAL_FIELDS)
        if required_logical_fields is None
        else set(required_logical_fields)
    )
    for logical, aliases in CITY_FIELD_ALIASES.items():
        for alias in aliases:
            actual = available.get(_normalized(alias))
            if actual:
                resolved[logical] = actual
                break
        if logical in required and logical not in resolved:
            continue
    missing = sorted(required - set(resolved))
    if missing:
        raise SchemaResolutionError(
            "live Cities schema is missing required brochure fields: " + ", ".join(missing)
        )
    return resolved


def _metric(package: Mapping[str, Any], key: str) -> Any:
    value = package.get("metrics", {}).get(key) if isinstance(package.get("metrics"), Mapping) else None
    if isinstance(value, Mapping):
        return value.get("value")
    return value


def _option_state(value: Any) -> Any:
    if value is None:
        return None
    return str(value).replace("_", " ").title()


def build_city_field_payload(
    package: Mapping[str, Any],
    field_map: Mapping[str, str],
) -> dict[str, Any]:
    """Map only non-null generated values to schema-confirmed field slugs."""
    freshness = package.get("freshness") or {}
    availability = package.get("availability") or {}
    city_update = package.get("city_weekly_update") or {}
    metadata = package.get("metadata") or {}
    fragments = package.get("fragments") or {}
    brochure = package.get("brochure_fragments") or {}
    forces = package.get("force_fragments") or {}
    logical_values: dict[str, Any] = {
        "market_state": package.get("market_state"),
        "freshness_state": _option_state(freshness.get("state")),
        "snapshot_timestamp": package.get("as_of"),
        "source_cutoff": package.get("source_cutoff"),
        "confidence_score": metadata.get("confidence_score"),
        "median_price_sqm": _metric(package, "median_price_sqm"),
        "units_available": _metric(package, "units_available"),
        "total_tracked_units": _metric(package, "total_tracked_units"),
        "active_developments": _metric(package, "active_developments"),
        "market_summary": fragments.get("market_thesis_html"),
        "investment_position": fragments.get("investment_position_html"),
        "deep_market_context": fragments.get("deep_market_context_html"),
        "regulatory_outlook": fragments.get("regulatory_outlook_html"),
        "methodology": fragments.get("methodology_html"),
        "tailwinds": forces.get("tailwinds"),
        "headwinds": forces.get("headwinds"),
        "source_health": metadata.get("source_health"),
        "neighborhood_brochure": brochure.get("neighborhood_brochure_html"),
        "investor_shortlist": brochure.get("investor_shortlist_html"),
        "evidence_ledger": brochure.get("evidence_ledger_html"),
        "refresh_label": f"Verified {str(package.get('as_of') or '')[:10]}" if package.get("as_of") else None,
        "shortlist_count": len(package.get("shortlist") or []),
        "view_all_url": package.get("view_all_url"),
        "generation_version": package.get("schema_version"),
    }
    # Keep weekly price data only when the source explicitly supplied it.
    if city_update:
        logical_values.update(
            {
                "weekly_price_sqm": city_update.get("current_price_sqm"),
                "weekly_previous_price_sqm": city_update.get("previous_price_sqm"),
                "weekly_change_percent": city_update.get("change_percent"),
            }
        )
    result: dict[str, Any] = {}
    for logical, value in logical_values.items():
        actual = field_map.get(logical)
        if not actual or value in (None, "", [], {}):
            continue
        if actual in PROTECTED_FIELDS or not actual.startswith("ci-"):
            raise PublicationError(f"refusing to write protected or non-ci field: {actual}")
        result[actual] = value
    return result


def build_brochure_field_payload(
    package: Mapping[str, Any],
    field_map: Mapping[str, str],
) -> dict[str, Any]:
    """Return only the three fields owned by the brochure refresh workflow."""
    all_fields = build_city_field_payload(package, field_map)
    owned_slugs = {
        field_map[logical]
        for logical in REQUIRED_BROCHURE_LOGICAL_FIELDS
        if field_map.get(logical)
    }
    return {field: value for field, value in all_fields.items() if field in owned_slugs}


def field_diff(before: Mapping[str, Any] | None, after: Mapping[str, Any]) -> dict[str, Any]:
    before = dict(before or {})
    added = {key: value for key, value in after.items() if key not in before}
    changed = {
        key: {"before": before[key], "after": value}
        for key, value in after.items()
        if key in before and before[key] != value
    }
    return {"changed": bool(added or changed), "added": added, "changed_fields": changed}


def guard_city_field_payload(payload: Mapping[str, Any]) -> None:
    forbidden = set(payload) & PROTECTED_FIELDS
    if forbidden:
        raise PublicationError(f"City payload includes protected fields: {sorted(forbidden)}")
    non_ci = {field for field in payload if not str(field).startswith("ci-")}
    if non_ci:
        raise PublicationError(f"City payload includes non-CI fields: {sorted(non_ci)}")


def validate_city_field_payload_schema(
    payload: Mapping[str, Any],
    schema: Mapping[str, Any],
) -> None:
    """Validate values against the live Webflow field types before staging."""
    guard_city_field_payload(payload)
    fields = {
        str(field.get("slug") or field.get("key")): field
        for field in _schema_fields(schema)
        if field.get("slug") or field.get("key")
    }
    unknown = sorted(set(payload) - set(fields))
    if unknown:
        raise SchemaResolutionError(f"City payload fields are absent from the live schema: {unknown}")
    not_editable = sorted(
        field_name for field_name in payload
        if fields[field_name].get("isEditable") is False
    )
    if not_editable:
        raise PublicationError(f"City payload includes non-editable fields: {not_editable}")

    for field_name, value in payload.items():
        field_type = str(fields[field_name].get("type") or "")
        valid = True
        if field_type in {"PlainText", "RichText", "Email", "Phone", "Link", "VideoLink"}:
            valid = isinstance(value, str)
        elif field_type == "Number":
            valid = isinstance(value, (int, float)) and not isinstance(value, bool)
        elif field_type == "Switch":
            valid = isinstance(value, bool)
        elif field_type == "DateTime":
            if not isinstance(value, str):
                valid = False
            else:
                try:
                    datetime.fromisoformat(value.replace("Z", "+00:00"))
                except ValueError:
                    valid = False
        if not valid:
            raise PublicationError(
                f"City payload value for {field_name} is incompatible with live type {field_type or 'unknown'}"
            )


class RequestsWebflowTransport:
    """Small, injectable Webflow v2 transport used only by the brochure job."""

    def __init__(self, *, api_key: str | None = None, session: Any = None, base_url: str = API_BASE, timeout: int = 30):
        self.api_key = api_key or os.getenv("WEBFLOW_API_KEY", "")
        self.session = session or requests.Session()
        self.base_url = base_url.rstrip("/")
        self.timeout = timeout

    def _headers(self) -> dict[str, str]:
        return {
            "Authorization": f"Bearer {self.api_key}",
            "api-version": "2.0.0",
            "Content-Type": "application/json",
            "Accept": "application/json",
        }

    def _request(self, method: str, path: str, **kwargs: Any) -> Mapping[str, Any]:
        kwargs.setdefault("headers", self._headers())
        kwargs.setdefault("timeout", self.timeout)
        response = self.session.request(method, f"{self.base_url}{path}", **kwargs)
        if response.status_code == 429:
            retry_after = response.headers.get("Retry-After", "1")
            try:
                delay = min(max(float(retry_after), 0.1), 10.0)
            except ValueError:
                delay = 1.0
            time.sleep(delay)
            response = self.session.request(method, f"{self.base_url}{path}", **kwargs)
        try:
            response.raise_for_status()
        except Exception as exc:
            detail = getattr(response, "text", "")
            raise PublicationError(f"Webflow {method} {path} failed ({response.status_code}): {detail[:500]}") from exc
        body = response.json() if getattr(response, "content", b"") else {}
        return body if isinstance(body, Mapping) else {"data": body}

    def get_collection_schema(self, collection_id: str) -> Mapping[str, Any]:
        return self._request("GET", f"/collections/{collection_id}")

    def get_item(
        self,
        collection_id: str,
        item_id: str,
        *,
        live: bool = False,
        cms_locale_id: str | None = None,
    ) -> Mapping[str, Any]:
        suffix = "/live" if live else ""
        params = {"cmsLocaleId": cms_locale_id} if cms_locale_id else None
        return self._request(
            "GET",
            f"/collections/{collection_id}/items/{item_id}{suffix}",
            params=params,
        )

    def patch_item(
        self,
        collection_id: str,
        item_id: str,
        field_data: Mapping[str, Any],
        *,
        cms_locale_id: str | None = None,
        is_draft: bool | None = True,
        is_archived: bool | None = False,
    ) -> Mapping[str, Any]:
        guard_city_field_payload(field_data)
        body: dict[str, Any] = {"fieldData": dict(field_data)}
        if cms_locale_id:
            body["cmsLocaleId"] = cms_locale_id
        if is_draft is not None:
            body["isDraft"] = is_draft
        if is_archived is not None:
            body["isArchived"] = is_archived
        return self._request(
            "PATCH",
            f"/collections/{collection_id}/items/{item_id}",
            json=body,
        )

    def publish_item(self, collection_id: str, item_id: str) -> Mapping[str, Any]:
        return self._request(
            "POST",
            f"/collections/{collection_id}/items/publish",
            json={"itemIds": [item_id]},
        )

    def verify_public_url(self, url: str, expected_tokens: tuple[str, ...]) -> Mapping[str, Any]:
        response = self.session.get(url, timeout=self.timeout)
        response.raise_for_status()
        body = response.text or ""
        missing = [token for token in expected_tokens if token and token not in body]
        return {"url": url, "status_code": response.status_code, "verified": not missing, "missing_tokens": missing}


def _remote_revision(item: Mapping[str, Any] | None) -> str | None:
    if not item:
        return None
    for key in ("revision", "lastUpdated", "lastUpdatedOn", "updatedOn"):
        if item.get(key) is not None:
            return str(item[key])
    return None


def _verify_fields(remote: Mapping[str, Any], expected: Mapping[str, Any]) -> list[str]:
    fields = _field_data(remote)
    return [key for key, value in expected.items() if fields.get(key) != value]


def publish_city_item(
    transport: WebflowTransport,
    *,
    collection_id: str,
    item_id: str,
    proposed_fields: Mapping[str, Any],
    public_url: str | None = None,
    verify_public: bool = True,
) -> dict[str, Any]:
    """Stage, publish, and verify one City item; never publishes the site."""
    guard_city_field_payload(proposed_fields)
    live_before = transport.get_item(collection_id, item_id, live=True)
    before_fields = _field_data(live_before)
    diff = field_diff(before_fields, proposed_fields)
    result: dict[str, Any] = {
        "collection_id": collection_id,
        "item_id": item_id,
        "changed": diff["changed"],
        "diff": diff,
        "before_fields": before_fields,
        "before_revision": _remote_revision(live_before),
        "published": False,
    }
    if not diff["changed"]:
        result.update({"status": "unchanged", "after_fields": before_fields, "after_revision": _remote_revision(live_before)})
        return result

    transport.patch_item(
        collection_id,
        item_id,
        {key: value for key, value in proposed_fields.items() if key in diff["added"] or key in diff["changed_fields"]},
    )
    # The mutation response is not relied upon for read-back; Webflow may
    # return a partial item envelope.  Read the staged item explicitly.
    staged = transport.get_item(collection_id, item_id, live=False)
    staged_mismatch = _verify_fields(staged, proposed_fields)
    if staged_mismatch:
        raise PublicationError(f"staged City read-back mismatch: {staged_mismatch}")

    try:
        transport.publish_item(collection_id, item_id)
        live_after = transport.get_item(collection_id, item_id, live=True)
        mismatch = _verify_fields(live_after, proposed_fields)
        if mismatch:
            raise PublicationError(f"published City read-back mismatch: {mismatch}")
        public_verification = None
        if public_url and verify_public:
            expected_tokens = tuple(
                token for token in (str(proposed_fields.get("ci-generation-version") or ""), str(proposed_fields.get("ci-snapshot-timestamp") or "")) if token
            )
            public_verification = transport.verify_public_url(public_url, expected_tokens)
            if not public_verification.get("verified"):
                raise PublicationError(f"public City URL did not expose the new generation: {public_verification.get('missing_tokens')}")
        result.update(
            {
                "status": "published",
                "published": True,
                "after_fields": _field_data(live_after),
                "after_revision": _remote_revision(live_after),
                "public_verification": public_verification,
            }
        )
        return result
    except Exception as exc:
        # Best-effort restore is intentionally explicit.  The caller can record
        # the rollback attempt and alert if Webflow refuses a null field reset.
        # Restore only fields this adapter owns.  Sending the complete live
        # fieldData would attempt to overwrite name/slug/html-content and
        # violate the one-item additive boundary.
        rollback_fields = {
            key: before_fields.get(key)
            for key in proposed_fields
            if key in before_fields
        }
        for key in proposed_fields:
            rollback_fields.setdefault(key, None)
        try:
            transport.patch_item(collection_id, item_id, rollback_fields)
            transport.publish_item(collection_id, item_id)
        except Exception as rollback_exc:
            raise PublicationError(
                str(exc), rollback_attempted=True, rollback_error=str(rollback_exc)
            ) from exc
        raise PublicationError(str(exc), rollback_attempted=True) from exc


def stage_city_item_locale(
    transport: WebflowTransport,
    *,
    collection_id: str,
    item_id: str,
    cms_locale_id: str,
    proposed_fields: Mapping[str, Any],
) -> dict[str, Any]:
    """Stage one localized CI field payload without publishing the item or site.

    The existing CMS locale variant must already exist. Draft/publication state
    is deliberately omitted from the PATCH so a locale update cannot unpublish
    or otherwise change the item's state.
    """
    if not cms_locale_id:
        raise PublicationError("a CMS locale ID is required to stage a localized City Brief")
    guard_city_field_payload(proposed_fields)
    before_item = transport.get_item(
        collection_id,
        item_id,
        live=False,
        cms_locale_id=cms_locale_id,
    )
    if before_item.get("isArchived"):
        raise PublicationError("archived City CMS locale variants cannot be staged")
    before_fields = _field_data(before_item)
    diff = field_diff(before_fields, proposed_fields)
    changed_fields = {
        key: value
        for key, value in proposed_fields.items()
        if key in diff["added"] or key in diff["changed_fields"]
    }
    result: dict[str, Any] = {
        "collection_id": collection_id,
        "item_id": item_id,
        "cms_locale_id": cms_locale_id,
        "changed": diff["changed"],
        "diff": diff,
        "before_fields": before_fields,
        "before_revision": _remote_revision(before_item),
        "published": False,
        "publish_called": False,
    }
    if not changed_fields:
        result.update({
            "status": "unchanged",
            "after_fields": before_fields,
            "after_revision": _remote_revision(before_item),
        })
        return result

    transport.patch_item(
        collection_id,
        item_id,
        changed_fields,
        cms_locale_id=cms_locale_id,
        is_draft=None,
        is_archived=None,
    )
    staged = transport.get_item(
        collection_id,
        item_id,
        live=False,
        cms_locale_id=cms_locale_id,
    )
    mismatch = _verify_fields(staged, changed_fields)
    if mismatch:
        raise PublicationError(f"localized City CMS staged read-back mismatch: {mismatch}")
    result.update({
        "status": "staged",
        "after_fields": _field_data(staged),
        "after_revision": _remote_revision(staged),
        "is_draft": staged.get("isDraft"),
    })
    return result


@contextmanager
def city_refresh_lock(city_slug: str, *, lock_dir: str | os.PathLike[str] = "/tmp"):
    """Acquire a non-blocking per-city process lock."""
    path = Path(lock_dir) / f"casamigo-city-brochure-{city_slug}.lock"
    path.parent.mkdir(parents=True, exist_ok=True)
    handle = path.open("a+")
    try:
        try:
            fcntl.flock(handle.fileno(), fcntl.LOCK_EX | fcntl.LOCK_NB)
        except BlockingIOError as exc:
            raise RuntimeError(f"a brochure refresh is already active for {city_slug}") from exc
        yield handle
    finally:
        try:
            fcntl.flock(handle.fileno(), fcntl.LOCK_UN)
        finally:
            handle.close()


def ensure_city_brochure_schema(connection: sqlite3.Connection) -> None:
    """Create the operational run-history table without touching Webflow."""
    connection.execute(
        """
        CREATE TABLE IF NOT EXISTS city_brochure_runs (
            id INTEGER PRIMARY KEY AUTOINCREMENT,
            run_id TEXT NOT NULL UNIQUE,
            city_slug TEXT NOT NULL,
            city_item_id TEXT NOT NULL,
            trigger TEXT NOT NULL,
            status TEXT NOT NULL,
            stage TEXT,
            input_checksum TEXT,
            content_checksum TEXT,
            selector_version TEXT,
            selected_ids_json TEXT,
            shortlist_json TEXT,
            change_set_json TEXT,
            validation_json TEXT,
            before_fields_json TEXT,
            proposed_fields_json TEXT,
            after_fields_json TEXT,
            remote_before_revision TEXT,
            remote_after_revision TEXT,
            public_url TEXT,
            public_verified INTEGER NOT NULL DEFAULT 0,
            error_stage TEXT,
            error TEXT,
            created_at TEXT NOT NULL,
            finished_at TEXT
        )
        """
    )
    # Keep the full prior shortlist, not only its IDs, so future runs can
    # classify material price/availability changes deterministically.
    columns = {
        row[1]
        for row in connection.execute("PRAGMA table_info(city_brochure_runs)").fetchall()
    }
    if "shortlist_json" not in columns:
        connection.execute("ALTER TABLE city_brochure_runs ADD COLUMN shortlist_json TEXT")
    connection.execute(
        "CREATE INDEX IF NOT EXISTS idx_city_brochure_runs_city ON city_brochure_runs(city_slug, created_at DESC)"
    )
    connection.commit()


class CityBrochureLedger:
    """Small persistence wrapper for run history and rollback payloads."""

    def __init__(self, connection: sqlite3.Connection):
        self.connection = connection
        ensure_city_brochure_schema(connection)

    def create_run(self, *, run_id: str, city_slug: str, city_item_id: str, trigger: str, package: Mapping[str, Any]) -> dict[str, Any]:
        self.connection.execute(
            """
            INSERT INTO city_brochure_runs
            (run_id, city_slug, city_item_id, trigger, status, stage,
             input_checksum, content_checksum, selector_version,
             selected_ids_json, shortlist_json, change_set_json, validation_json, created_at)
            VALUES (?, ?, ?, ?, 'running', 'package', ?, ?, ?, ?, ?, ?, ?, ?)
            """,
            (
                run_id,
                city_slug,
                city_item_id,
                trigger,
                (package.get("metadata") or {}).get("input_snapshot_checksum"),
                (package.get("metadata") or {}).get("generated_content_checksum"),
                package.get("selector_version"),
                _json([item.get("property_listing_id") for item in package.get("shortlist") or []]),
                _json(package.get("shortlist") or []),
                _json(package.get("change_set") or {}),
                _json(package.get("validation") or {}),
                _now(),
            ),
        )
        self.connection.commit()
        return self.get(run_id) or {}

    def update(self, run_id: str, *, status: str | None = None, stage: str | None = None, **fields: Any) -> dict[str, Any]:
        allowed = {
            "before_fields", "proposed_fields", "after_fields", "remote_before_revision",
            "remote_after_revision", "public_url", "public_verified", "error_stage", "error",
        }
        unknown = set(fields) - allowed
        if unknown:
            raise ValueError(f"unsupported brochure ledger fields: {sorted(unknown)}")
        updates: dict[str, Any] = {}
        if status is not None:
            updates["status"] = status
        if stage is not None:
            updates["stage"] = stage
        for key, value in fields.items():
            column = f"{key}_json" if key in {"before_fields", "proposed_fields", "after_fields"} else key
            updates[column] = _json(value) if key in {"before_fields", "proposed_fields", "after_fields"} else value
        if status in {"succeeded", "failed", "rolled_back", "draft", "review_required", "dry_run"}:
            updates["finished_at"] = _now()
        if not updates:
            return self.get(run_id) or {}
        assignments = ", ".join(f"{key}=?" for key in updates)
        self.connection.execute(
            f"UPDATE city_brochure_runs SET {assignments} WHERE run_id=?",
            (*updates.values(), run_id),
        )
        self.connection.commit()
        return self.get(run_id) or {}

    def get(self, run_id: str) -> dict[str, Any] | None:
        row = self.connection.execute("SELECT * FROM city_brochure_runs WHERE run_id=?", (run_id,)).fetchone()
        if not row:
            return None
        if isinstance(row, sqlite3.Row):
            result = dict(row)
        else:
            columns = [column[0] for column in self.connection.execute("SELECT * FROM city_brochure_runs LIMIT 0").description or ()]
            result = dict(zip(columns, row))
        for key in ("selected_ids", "shortlist", "change_set", "validation", "before_fields", "proposed_fields", "after_fields"):
            raw_key = f"{key}_json"
            result[key] = _decode(result.pop(raw_key, None))
        return result

    def latest_successful(self, city_slug: str) -> dict[str, Any] | None:
        row = self.connection.execute(
            "SELECT run_id FROM city_brochure_runs WHERE city_slug=? AND status='succeeded' ORDER BY id DESC LIMIT 1",
            (city_slug,),
        ).fetchone()
        return self.get(row[0]) if row else None

    def get_by_content_checksum(self, city_slug: str, content_checksum: str) -> dict[str, Any] | None:
        row = self.connection.execute(
            """
            SELECT run_id FROM city_brochure_runs
            WHERE city_slug=? AND content_checksum=?
            ORDER BY id DESC LIMIT 1
            """,
            (city_slug, content_checksum),
        ).fetchone()
        return self.get(row[0]) if row else None
