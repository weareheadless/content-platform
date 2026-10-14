"""Helpers for passing an immutable publication payload to worker subprocesses."""
from __future__ import annotations

import json
import os

from .html_utils import unescape_html_entities


PAYLOAD_ENV = "MCP_PUBLICATION_PAYLOAD_JSON"


def load_payload() -> dict | None:
    """Load the worker's pinned payload, if this process was given one."""
    raw = os.getenv(PAYLOAD_ENV)
    if not raw:
        return None
    try:
        payload = json.loads(raw)
    except (TypeError, ValueError) as exc:
        raise RuntimeError("invalid MCP publication payload") from exc
    if not isinstance(payload, dict):
        raise RuntimeError("MCP publication payload must be an object")
    return payload


def structured(payload: dict | None, fallback: dict | None = None) -> dict:
    """Prefer the pinned structured extraction, including an intentional empty value."""
    if isinstance(payload, dict) and "structured" in payload:
        value = payload.get("structured")
        if not isinstance(value, dict):
            return {}
        result = dict(value)
        # Older pinned publication payloads predate typed dimensions. Recover
        # only fields that did not exist in that payload schema from the current
        # catalog projection; an explicit null remains an intentional null.
        for key in (
            "size_m2_min", "size_m2_max", "lot_area_m2_min", "lot_area_m2_max",
            "bedrooms_min", "bedrooms_max", "bathrooms", "fact_evidence",
            "fact_conflicts", "manual_fact_overrides", "operating_costs",
            "operating_cost_conflicts", "investment_metrics",
        ):
            if key not in result and isinstance(fallback, dict) and fallback.get(key) is not None:
                result[key] = fallback[key]
        for key in ("description", "summary"):
            if isinstance(result.get(key), str):
                result[key] = unescape_html_entities(result[key])
        return result
    return fallback if isinstance(fallback, dict) else {}


def price_sqm_rows(payload: dict | None, fallback: list[dict] | None = None) -> list[dict]:
    """Adapt the catalog payload's compact price/sqm projection to legacy rows."""
    if not isinstance(payload, dict) or "price_per_sqm" not in payload:
        return fallback if isinstance(fallback, list) else []
    price = payload.get("price_per_sqm") or {}
    values = price.get("values") if isinstance(price, dict) else None
    row = dict(values) if isinstance(values, dict) else {}
    if isinstance(price, dict) and price.get("currency"):
        row["currency"] = price["currency"]
    for key in ("size_m2_min", "size_m2_max"):
        if payload.get(key) is not None:
            row[key] = payload[key]
    return [row] if row else []


def _payload_entries(payload: dict | None, payload_key: str) -> list[dict]:
    """Flatten a list or grouped list from a pinned payload."""
    if not isinstance(payload, dict) or payload_key not in payload:
        return []
    value = payload.get(payload_key)
    if isinstance(value, list):
        return [item for item in value if isinstance(item, dict)]
    if not isinstance(value, dict):
        return []
    entries = []
    for group in value.values():
        if isinstance(group, list):
            entries.extend(item for item in group if isinstance(item, dict))
    return entries


def document_entries(payload: dict | None, doc_type: str) -> list[dict]:
    """Return the source-document metadata captured in the pinned payload."""
    return [
        entry for entry in _payload_entries(payload, "documents")
        if entry.get("type") == doc_type
    ]


def filter_documents(docs: list[dict], payload: dict | None,
                     payload_key: str) -> list[dict]:
    """Limit mutable catalog rows to sources present in the pinned payload."""
    docs = [doc for doc in docs if doc.get("publicly_shareable", 1)]
    if not isinstance(payload, dict) or payload_key not in payload:
        return docs
    wanted = [str(item.get("name") or "") for item in
              _payload_entries(payload, payload_key) if item.get("name")]
    manifest = payload.get("_source_manifest") or []
    ids_by_name = {
        str(item.get("drive_name") or ""): str(item.get("drive_file_id") or "")
        for item in manifest
        if isinstance(item, dict) and item.get("drive_name") and item.get("drive_file_id")
    }
    if ids_by_name:
        by_id = {
            str(doc.get("drive_file_id") or ""): doc
            for doc in docs
            if doc.get("drive_file_id")
        }
        return [by_id[ids_by_name[name]] for name in wanted
                if ids_by_name.get(name) in by_id]
    by_name = {
        str(doc.get("drive_name") or ""): doc
        for doc in docs
        if doc.get("drive_name")
    }
    return [by_name[name] for name in wanted if name in by_name]


def source_manifest_mismatch(payload: dict | None, docs: list[dict]) -> str | None:
    """Return a safe-stop reason when the pinned source rows no longer match."""
    manifest = payload.get("_source_manifest") if isinstance(payload, dict) else None
    if not isinstance(manifest, list):
        return None
    current = {
        str(doc.get("drive_file_id") or ""): doc
        for doc in docs
        if doc.get("drive_file_id")
    }
    for expected in manifest:
        if not isinstance(expected, dict):
            continue
        file_id = str(expected.get("drive_file_id") or "")
        actual = current.get(file_id)
        if not actual:
            return f"source document disappeared: {expected.get('drive_name') or file_id}"
        for key in ("md5", "modified_time", "size_bytes", "publicly_shareable"):
            value = expected.get(key)
            if value is not None and actual.get(key) != value:
                return f"source document changed: {expected.get('drive_name') or file_id}"
    return None
