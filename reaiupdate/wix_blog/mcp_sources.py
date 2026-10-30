"""Read-only, citation-aware context from the MCP SQLite catalog for Wix Blog.

This deliberately does not import the MCP catalog's mutating initialization
path, Qdrant, or Webflow code. Only active/current/healthy development records
and publicly-shareable source documents can enter a Wix Blog article packet.
"""
from __future__ import annotations

import hashlib
import json
from pathlib import Path
import re
import sqlite3
from datetime import datetime, timedelta, timezone
from typing import Any
from urllib.parse import urlparse


DEFAULT_MCP_CATALOG = Path("/MCP/data/mcp_catalog.db")
MCP_STORAGE_ROOT = Path("/MCP/storage").resolve()
MAX_DEVELOPMENTS = 3
MAX_DOCUMENTS_PER_DEVELOPMENT = 3
MAX_RECENT_SOURCES = 30
MAX_RECENT_SOURCE_AGE_DAYS = 30
FACT_FIELDS = (
    "price_range", "currency", "unit_types", "amenities", "region",
    "description", "delivery", "financing_plan",
)


def _identity(value: Any) -> str:
    return re.sub(r"[^a-z0-9]+", " ", str(value or "").casefold()).strip()


def _parse_modified(value: Any) -> datetime | None:
    text = str(value or "").strip()
    if not text:
        return None
    try:
        parsed = datetime.fromisoformat(text.replace("Z", "+00:00"))
        return parsed.replace(tzinfo=timezone.utc) if parsed.tzinfo is None else parsed.astimezone(timezone.utc)
    except ValueError:
        return None


def _safe_public_url(value: Any) -> bool:
    parsed = urlparse(str(value or "").strip())
    host = (parsed.hostname or "").casefold()
    return bool(
        parsed.scheme == "https" and host and not parsed.username and not parsed.password
        and "vertexaisearch.cloud.google.com" not in host
    )


def _compact_fact(value: Any, *, depth=0) -> Any:
    if isinstance(value, str):
        return " ".join(value.split())[:800]
    if isinstance(value, (int, float, bool)) or value is None:
        return value
    if depth >= 2:
        return str(value)[:200]
    if isinstance(value, list):
        return [_compact_fact(item, depth=depth + 1) for item in value[:10]]
    if isinstance(value, dict):
        return {str(key)[:80]: _compact_fact(item, depth=depth + 1)
                for key, item in list(value.items())[:12]}
    return str(value)[:200]


def _verified_quote(text_path: Any, quote: Any) -> str | None:
    """Return a quote only when it is found in an allowed shareable text file."""
    value = " ".join(str(quote or "").split())
    if not value:
        return None
    try:
        path = Path(str(text_path)).resolve()
        if not path.is_relative_to(MCP_STORAGE_ROOT):
            return None
        source = " ".join(path.read_text(encoding="utf-8", errors="ignore").split())
    except (OSError, ValueError):
        return None
    return value if value.casefold() in source.casefold() else None


def load_mcp_article_context(
    development_names: list[str] | tuple[str, ...],
    *,
    db_path: str | Path | None = None,
) -> dict[str, Any]:
    """Resolve exact development names into a small public-source evidence packet.

    A missing database, non-exact match, ambiguity, or schema/read error degrades
    to an explicit status and never triggers MCP database initialization.
    ``price_sqm`` and manual fact overrides are intentionally excluded.
    """
    requested = list(dict.fromkeys(
        value.strip() for value in development_names
        if isinstance(value, str) and value.strip()
    ))[:MAX_DEVELOPMENTS]
    if not requested:
        return {"status": "not_requested", "developments": [], "sources": [], "issues": []}
    catalog = Path(db_path or DEFAULT_MCP_CATALOG)
    if not catalog.is_file():
        return {"status": "unavailable", "developments": [], "sources": [],
                "issues": ["MCP catalog is not present on this host"]}

    uri = f"file:{catalog.resolve().as_posix()}?mode=ro"
    try:
        connection = sqlite3.connect(uri, uri=True, timeout=3)
        connection.row_factory = sqlite3.Row
        connection.execute("PRAGMA query_only = ON")
        eligible = connection.execute(
            """
            SELECT d.slug, d.name
              FROM developments AS d
              JOIN drive_scan_state AS s ON s.dev_slug = d.slug
              JOIN development_drive_mappings AS m
                ON m.dev_slug = d.slug AND m.is_current = 1
             WHERE lower(coalesce(d.lifecycle_state, '')) = 'active'
               AND lower(coalesce(d.data_state, '')) = 'current'
               AND lower(coalesce(s.source_health, '')) = 'healthy'
               AND lower(coalesce(m.mapping_state, '')) = 'verified'
               AND lower(coalesce(m.folder_kind, '')) = 'development_root'
            """
        ).fetchall()
    except sqlite3.Error as exc:
        try:
            connection.close()
        except (NameError, sqlite3.Error):
            pass
        return {"status": "unavailable", "developments": [], "sources": [],
                "issues": [f"MCP read-only catalog query failed ({type(exc).__name__})"]}

    exact_by_identity: dict[str, list[dict[str, str]]] = {}
    for row in eligible:
        record = {"slug": str(row["slug"]), "name": str(row["name"])}
        exact_by_identity.setdefault(_identity(record["name"]), []).append(record)
        exact_by_identity.setdefault(_identity(record["slug"]), []).append(record)

    resolved: list[dict[str, Any]] = []
    sources: list[dict[str, Any]] = []
    issues: list[str] = []
    try:
        for query in requested:
            matches = {
                (row["slug"], row["name"]): row
                for row in exact_by_identity.get(_identity(query), [])
            }
            candidates = list(matches.values())
            if len(candidates) != 1:
                issues.append(
                    f"{query!r}: no exact active/current MCP match" if not candidates
                    else f"{query!r}: ambiguous exact MCP match"
                )
                continue
            development = candidates[0]
            docs = connection.execute(
                """
                SELECT d.drive_file_id, d.drive_name, d.doc_type, d.public_url,
                       d.modified_time, d.extracted_at, d.text_path, e.data
                  FROM documents AS d
                  LEFT JOIN extracted AS e
                    ON e.dev_slug = d.dev_slug AND e.drive_file_id = d.drive_file_id
                 WHERE d.dev_slug = ?
                   AND d.publicly_shareable = 1
                   AND lower(coalesce(d.relevance, '')) != 'mismatch'
                   AND d.doc_type IN ('brochure', 'price_list', 'availability_map', 'technical_specs')
                   AND d.public_url LIKE 'https://%'
                 ORDER BY coalesce(d.modified_time, d.extracted_at, '') DESC, d.id DESC
                 LIMIT ?
                """,
                (development["slug"], MAX_DOCUMENTS_PER_DEVELOPMENT * 4),
            ).fetchall()
            selected_sources = []
            for doc in docs:
                if not _safe_public_url(doc["public_url"]):
                    continue
                try:
                    extracted = json.loads(doc["data"] or "{}")
                except (TypeError, json.JSONDecodeError):
                    extracted = {}
                if not isinstance(extracted, dict):
                    extracted = {}
                facts = {
                    field: extracted[field] for field in FACT_FIELDS
                    if extracted.get(field) not in (None, "", [], {})
                }
                if not facts and not doc["drive_name"]:
                    continue
                internal_id = str(doc["drive_file_id"] or doc["drive_name"] or "source")
                opaque_id = hashlib.sha256(internal_id.encode("utf-8")).hexdigest()[:12]
                source_id = f"mcp:{development['slug']}:{opaque_id}"
                source = {
                    "id": source_id,
                    "title": str(doc["drive_name"] or doc["doc_type"] or "MCP source document"),
                    "publisher": "MCP public-shareable catalog document",
                    "published_at": "",
                    "modified_at": str(doc["modified_time"] or ""),
                    "extracted_at": str(doc["extracted_at"] or ""),
                    "url": str(doc["public_url"]),
                    "city": str(development["name"]),
                    "source_type": str(doc["doc_type"]),
                    "mcp_document": True,
                }
                source_quote = _verified_quote(doc["text_path"], extracted.get("listing_type_source_quote"))
                if source_quote:
                    facts["verified_listing_type"] = {
                        "value": extracted.get("listing_type"), "source_quote": source_quote,
                    }
                source_record = {**source, "facts": {
                    key: _compact_fact(value) for key, value in facts.items()
                }}
                selected_sources.append(source_record)
                if len(selected_sources) >= MAX_DOCUMENTS_PER_DEVELOPMENT:
                    break
            resolved.append({
                "slug": development["slug"],
                "name": development["name"],
                "source_ids": [record["id"] for record in selected_sources],
            })
            sources.extend(selected_sources)
    except sqlite3.Error as exc:
        return {"status": "unavailable", "developments": [], "sources": [],
                "issues": [f"MCP source projection failed ({type(exc).__name__})"]}
    finally:
        connection.close()

    return {
        "status": "resolved" if resolved else "no_exact_match",
        "developments": resolved,
        "sources": sources,
        "issues": issues,
    }


def load_recent_mcp_article_sources(
    *,
    db_path: str | Path | None = None,
    now: datetime | None = None,
    max_age_days: int = MAX_RECENT_SOURCE_AGE_DAYS,
) -> dict[str, Any]:
    """Project a small set of recent, shareable MCP source updates for editorial triage."""
    catalog = Path(db_path or DEFAULT_MCP_CATALOG)
    if not catalog.is_file():
        return {"status": "unavailable", "sources": [],
                "issues": ["MCP catalog is not present on this host"]}
    reference = now or datetime.now(timezone.utc)
    if reference.tzinfo is None:
        reference = reference.replace(tzinfo=timezone.utc)
    uri = f"file:{catalog.resolve().as_posix()}?mode=ro"
    try:
        connection = sqlite3.connect(uri, uri=True, timeout=3)
        connection.row_factory = sqlite3.Row
        connection.execute("PRAGMA query_only = ON")
        rows = connection.execute(
            """
            SELECT d.dev_slug, v.name AS development_name, d.drive_file_id, d.drive_name,
                   d.doc_type, d.public_url, d.modified_time, d.text_path, e.data
              FROM documents AS d
              JOIN developments AS v ON v.slug = d.dev_slug
              JOIN drive_scan_state AS s ON s.dev_slug = v.slug
              JOIN development_drive_mappings AS m
                ON m.dev_slug = v.slug AND m.is_current = 1
              LEFT JOIN extracted AS e
                ON e.dev_slug = d.dev_slug AND e.drive_file_id = d.drive_file_id
             WHERE d.publicly_shareable = 1
               AND lower(coalesce(d.relevance, '')) != 'mismatch'
               AND d.doc_type IN ('brochure', 'price_list', 'availability_map', 'technical_specs')
               AND d.public_url LIKE 'https://%'
               AND lower(coalesce(v.lifecycle_state, '')) = 'active'
               AND lower(coalesce(v.data_state, '')) = 'current'
               AND lower(coalesce(s.source_health, '')) = 'healthy'
               AND lower(coalesce(m.mapping_state, '')) = 'verified'
               AND lower(coalesce(m.folder_kind, '')) = 'development_root'
             ORDER BY coalesce(d.modified_time, '') DESC, d.id DESC
             LIMIT ?
            """,
            (MAX_RECENT_SOURCES * 5,),
        ).fetchall()
    except sqlite3.Error as exc:
        try:
            connection.close()
        except (NameError, sqlite3.Error):
            pass
        return {"status": "unavailable", "sources": [],
                "issues": [f"MCP recent-source query failed ({type(exc).__name__})"]}

    sources = []
    seen = set()
    try:
        for row in rows:
            modified = _parse_modified(row["modified_time"])
            if (not modified or not timedelta(0) <= reference - modified
                    <= timedelta(days=max_age_days) or not _safe_public_url(row["public_url"])):
                continue
            identity = (str(row["dev_slug"]), str(row["drive_file_id"]))
            if identity in seen:
                continue
            seen.add(identity)
            try:
                extracted = json.loads(row["data"] or "{}")
            except (TypeError, json.JSONDecodeError):
                extracted = {}
            if not isinstance(extracted, dict):
                extracted = {}
            facts = {
                field: _compact_fact(extracted[field]) for field in FACT_FIELDS
                if extracted.get(field) not in (None, "", [], {})
            }
            file_id = str(row["drive_file_id"] or row["drive_name"] or "source")
            opaque_id = hashlib.sha256(file_id.encode("utf-8")).hexdigest()[:12]
            source_id = f"mcp-recent:{row['dev_slug']}:{opaque_id}"
            source = {
                "id": source_id,
                "title": str(row["drive_name"] or row["doc_type"] or "MCP source document"),
                "publisher": "MCP public-shareable catalog document",
                "published_at": "",
                "modified_at": modified.isoformat(),
                "url": str(row["public_url"]),
                "development_name": str(row["development_name"]),
                "source_type": str(row["doc_type"]),
                "facts": facts,
                "mcp_document": True,
            }
            quote = _verified_quote(row["text_path"], extracted.get("listing_type_source_quote"))
            if quote:
                source["facts"]["verified_listing_type"] = {
                    "value": extracted.get("listing_type"), "source_quote": quote,
                }
            sources.append(source)
            if len(sources) >= MAX_RECENT_SOURCES:
                break
    finally:
        connection.close()
    return {"status": "available" if sources else "no_recent_shareable_updates",
            "sources": sources, "issues": []}
