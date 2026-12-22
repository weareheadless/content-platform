# -*- coding: utf-8 -*-
"""Source-side Step 11 ingestion client primitives.

This module is the source half of ``docs/INGESTION-API.md`` (contract pinned at
headless-platform ``b20db7f``).  It is deliberately standalone:

* RFC 8785 canonical JSON and SHA-256 hashes (batch body hash and semantic
  item hash with transport media URLs excluded);
* a dry-run-first batch client for ``/api/ingest/v1/sites/{siteId}/batches``
  that never sends a live write from a test process;
* a per-(site, source, externalId) revision ledger stored in the caller's
  existing SQLite connection, so content, media-only and tombstone revisions
  share one strictly increasing sequence; and
* reconcile digest/report helpers.  Reconcile never writes on the platform and
  never withdraws an item just because a digest omits it.

No function opens a database or creates a connection.  Pass an existing
``sqlite3.Connection`` to :class:`RevisionLedger`; the caller owns transaction
commit/rollback.  The client accepts an injectable transport and therefore
performs no network I/O unless a caller makes a real request or passes the
built-in ``urllib`` transport.  Live write methods refuse to run under tests.

Intended flow::

    ledger = RevisionLedger(conn, site_id="costa-atlas-demo")
    revision = ledger.next_revision("jade")
    item = {... , "externalId": "jade", "revision": revision}
    client = IngestionClient("costa-atlas-demo", token, ledger=ledger)
    receipt = client.dry_run([item], mode="replace")
    # After the platform accepts a live batch, record the item locally:
    ledger.record_item(item)
"""
from __future__ import annotations

import copy
import hashlib
import json
import math
import os
import re
import sqlite3
import sys
import urllib.error
import urllib.parse
import urllib.request
from dataclasses import dataclass
from datetime import datetime, timezone
from pathlib import Path
from typing import Any, Callable, Iterable, Mapping, Sequence

API_VERSION = 1
DEFAULT_API_BASE = "https://app.weareheadless.com/api/ingest/v1"
DEFAULT_SOURCE = "srv-content-platform"
DEFAULT_TIMEOUT = 30.0

WRITE_MODES = ("replace", "patch", "backfill")
MODES = WRITE_MODES + ("reconcile",)

# Contract §8 batch limits (items, media refs, bytes).
_MIB = 1024 * 1024
BATCH_LIMITS = {
    "replace": {"items": 50, "media": 1000, "media_per_item": 100,
                "bytes": 4 * _MIB},
    "patch": {"items": 50, "media": 1000, "media_per_item": 100,
              "bytes": 4 * _MIB},
    "backfill": {"items": 200, "media": 8000, "media_per_item": 100,
                 "bytes": 8 * _MIB},
    "reconcile": {"items": 2000, "media": 0, "media_per_item": 0,
                  "bytes": 2 * _MIB},
}

REVISION_KINDS = ("content", "media", "withdrawal")
_HASH_RE = re.compile(r"^[0-9a-fA-F]{64}$")
_TIMESTAMP_RE = re.compile(
    r"^\d{4}-\d{2}-\d{2}T\d{2}:\d{2}:\d{2}(?:\.\d+)?Z$"
)
_MEDIA_ARRAYS = ("media", "constructionUpdates")


class IngestionError(RuntimeError):
    """Base error for the source-side ingestion client."""


class ValidationError(IngestionError, ValueError):
    """The caller supplied a value the contract does not allow."""


class BatchLimitError(ValidationError):
    """The batch exceeds a contract §8 limit."""


class LiveWriteRefused(IngestionError):
    """A live write was attempted from a test process."""


class RevisionError(ValidationError):
    """A revision attempted to move backwards or reused a sequence number."""


class IngestionAPIError(IngestionError):
    """The ingestion API answered with an error status."""

    def __init__(self, status: int, code: str | None, message: str,
                 body: Any = None):
        self.status = status
        self.code = code
        self.message = message
        self.body = body
        detail = f" ({code})" if code else ""
        super().__init__(f"ingestion API HTTP {status}{detail}: {message}")


# ── RFC 8785 canonical JSON ────────────────────────────────────────────────

def _format_js_number(value: float) -> str:
    """Serialize a finite float like ECMAScript Number::toString.

    Python's ``repr`` already yields the shortest round-tripping decimal
    digits; this only rearranges them into the ECMAScript/RFC 8785 layout
    (plain decimal for 1e-6 <= abs < 1e21, exponent without leading zeros,
    -0 as "0").
    """
    if not math.isfinite(value):
        raise ValidationError("canonical JSON cannot encode NaN or Infinity")
    if value == 0:
        return "0"
    sign = "-" if value < 0 else ""
    text = repr(abs(value))
    if "e" in text or "E" in text:
        mantissa, exponent_text = re.split("[eE]", text)
        exponent = int(exponent_text)
    else:
        mantissa, exponent = text, 0
    if "." in mantissa:
        int_part, frac_part = mantissa.split(".", 1)
    else:
        int_part, frac_part = mantissa, ""
    raw_digits = int_part + frac_part
    leading_zeros = len(raw_digits) - len(raw_digits.lstrip("0"))
    digits = raw_digits.lstrip("0").rstrip("0")
    if not digits:
        return "0"
    decimal_point = len(int_part) + exponent - leading_zeros
    k = len(digits)
    if k <= decimal_point <= 21:
        return sign + digits + "0" * (decimal_point - k)
    if 0 < decimal_point <= 21:
        return sign + digits[:decimal_point] + "." + digits[decimal_point:]
    if -6 < decimal_point <= 0:
        return sign + "0." + "0" * (-decimal_point) + digits
    if k == 1:
        coefficient = digits
    else:
        coefficient = digits[0] + "." + digits[1:]
    exponent_value = decimal_point - 1
    exponent_sign = "+" if exponent_value >= 0 else "-"
    return sign + coefficient + "e" + exponent_sign + str(abs(exponent_value))


def _encode_json_string(value: str) -> str:
    # Reject unpaired surrogates before json.dumps can escape them; RFC 8785
    # canonical JSON is UTF-8 and cannot carry an invalid scalar value.
    try:
        value.encode("utf-8")
    except UnicodeEncodeError as exc:
        raise ValidationError("string is not valid Unicode") from exc
    return json.dumps(value, ensure_ascii=False)


def canonical_json(value: Any) -> str:
    """Return the RFC 8785 canonical JSON text for a JSON value."""
    if value is None:
        return "null"
    if value is True:
        return "true"
    if value is False:
        return "false"
    if isinstance(value, bool):  # defensive; bool is checked above
        return "true" if value else "false"
    if isinstance(value, int):
        return str(value)
    if isinstance(value, float):
        return _format_js_number(value)
    if isinstance(value, str):
        return _encode_json_string(value)
    if isinstance(value, (list, tuple)):
        return "[" + ",".join(canonical_json(entry) for entry in value) + "]"
    if isinstance(value, Mapping):
        keys = []
        for key in value:
            if not isinstance(key, str):
                raise ValidationError("canonical JSON object keys must be strings")
            keys.append(key)
        # RFC 8785 sorts object members by UTF-16 code units, not code points.
        keys.sort(key=lambda key: key.encode("utf-16-be"))
        members = (
            _encode_json_string(key) + ":" + canonical_json(value[key])
            for key in keys
        )
        return "{" + ",".join(members) + "}"
    raise ValidationError(
        f"canonical JSON cannot encode {type(value).__name__}")


def canonical_bytes(value: Any) -> bytes:
    """UTF-8 bytes of the RFC 8785 canonical JSON for ``value``."""
    return canonical_json(value).encode("utf-8")


def sha256_canonical(value: Any) -> str:
    """Lowercase SHA-256 hex of the canonical JSON of ``value``."""
    return hashlib.sha256(canonical_bytes(value)).hexdigest()


def body_hash(envelope: Mapping[str, Any]) -> str:
    """The ``X-Ingest-SHA256`` value for a batch envelope."""
    return sha256_canonical(envelope)


def semantic_item_payload(item: Mapping[str, Any]) -> dict:
    """Copy of an item with transport media URLs removed.

    Every ``media[].url`` and ``constructionUpdates[].url`` is dropped;
    ``sha256``, ``source_page``, captions, provenance and every other field
    remain part of the semantic identity.  The input is never mutated.
    """
    if not isinstance(item, Mapping):
        raise ValidationError("item must be an object")
    payload = copy.deepcopy(dict(item))
    for field in _MEDIA_ARRAYS:
        entries = payload.get(field)
        if not isinstance(entries, list):
            continue
        for entry in entries:
            if isinstance(entry, dict):
                entry.pop("url", None)
    return payload


def semantic_item_hash(item: Mapping[str, Any]) -> str:
    """Contract §6.1 semantic hash (transport media URLs excluded)."""
    return sha256_canonical(semantic_item_payload(item))


# Common spelling in the contract.
semantic_hash = semantic_item_hash


def _normalize_hash(value: Any, *, label: str = "hash") -> str:
    if not isinstance(value, str) or not _HASH_RE.match(value):
        raise ValidationError(f"{label} must be 64 hexadecimal characters")
    return value.lower()


def _utc_now() -> str:
    return datetime.now(timezone.utc).replace(microsecond=0).isoformat().replace(
        "+00:00", "Z")


def _validate_timestamp(value: Any, *, label: str = "timestamp") -> str:
    if not isinstance(value, str) or not _TIMESTAMP_RE.match(value):
        raise ValidationError(
            f"{label} must be a UTC RFC 3339 timestamp like "
            "2026-12-21T12:00:00Z")
    try:
        datetime.fromisoformat(value.replace("Z", "+00:00"))
    except ValueError as exc:
        raise ValidationError(f"{label} is not a valid RFC 3339 timestamp") from exc
    return value


def _validate_mode(mode: Any) -> str:
    if mode not in MODES:
        raise ValidationError(
            f"invalid mode {mode!r}; expected one of {', '.join(MODES)}")
    return mode


# Legacy Atlas fields the owner agreed may go empty when an MCP item adopts an
# existing row (freshness and editorial fields, the free-text town and the
# neighbourhood name). Clearing anything else is unclean and holds the item.
ADOPT_CLEARABLE = frozenset({
    "freshness", "freshness_as_of", "memo", "rating", "verdict", "town", "neighbourhood",
})


# Atlas column -> the item fields whose deliberate null explains its clear.
# Owner D2 (2026-12-22): a fact our sources do not state is sent as null with
# its reason; Atlas clearing its unsourced legacy value is then correct.
CLEAR_EXPLAINED_BY = {
    "size_m2_min": ("facts.sizeM2Min",), "size_m2_max": ("facts.sizeM2Max",),
    "bedrooms_min": ("facts.bedroomsMin",), "bedrooms_max": ("facts.bedroomsMax",),
    "bathrooms": ("facts.bathrooms",),
    "lot_area_m2_min": ("facts.lotAreaM2Min",), "lot_area_m2_max": ("facts.lotAreaM2Max",),
    "total_units": ("facts.totalUnits",), "developer": ("facts.developer",),
    "delivery_date": ("facts.deliveryDate",),
    "delivery_status": ("facts.deliveryStatus",),
    "financing_plan": ("facts.financingPlan",),
    "currency": ("facts.price.currency",),
    "price_from": ("facts.price.from",), "price_to": ("facts.price.to",),
    "price_sheet_date": ("facts.price.sheetDateMin", "facts.price.sheetDateMax"),
    "price_per_sqm": ("facts.pricePerSqm",),
    "sales_progress": ("facts.salesProgress",),
    "price_position": ("facts.pricePosition",),
    "confidence": ("facts.confidence",),
}


def _missing_fields(missing_reasons: Any) -> set[str]:
    fields = set()
    for entry in missing_reasons or ():
        if isinstance(entry, Mapping) and entry.get("reason"):
            fields.add(str(entry.get("field") or ""))
        elif isinstance(entry, str):
            fields.add(entry)
    return fields


def warnings_acceptable(warnings: Any, missing_reasons: Any = ()) -> bool:
    """True for no warnings, or only adopt-clears that are explained.

    A clear is explained when the field is one of the agreed legacy fields, or
    when the item deliberately sends it as null with a recorded missing reason
    (owner D2). Any other warning, or a clear of a field we did not mean to
    leave empty, is an unexplained loss and holds the item.
    """
    if not isinstance(warnings, list):
        return False
    missing = _missing_fields(missing_reasons)
    for warning in warnings:
        code, _, fields = str(warning).partition(":")
        names = {name.strip() for name in fields.split(",") if name.strip()}
        if code != "field_cleared_on_adopt" or not names:
            return False
        for name in names - ADOPT_CLEARABLE:
            explained_by = CLEAR_EXPLAINED_BY.get(name)
            if not explained_by or not all(f in missing for f in explained_by):
                return False
    return True


def _validate_item_identity(item: Any) -> dict:
    if not isinstance(item, dict):
        raise ValidationError("each item must be an object")
    external_id = item.get("externalId")
    if not isinstance(external_id, str) or not external_id.strip():
        raise ValidationError("each item requires a non-empty externalId")
    revision = item.get("revision")
    if (not isinstance(revision, int) or isinstance(revision, bool)
            or revision <= 0):
        raise ValidationError("each item requires a positive integer revision")
    if "withdrawn" in item and not isinstance(item["withdrawn"], bool):
        raise ValidationError("withdrawn must be a boolean")
    if "semanticHash" in item and item["semanticHash"] is not None:
        _normalize_hash(item["semanticHash"], label="semanticHash")
    return item


def _media_reference_count(item: Mapping[str, Any]) -> int:
    total = 0
    for field in _MEDIA_ARRAYS:
        if field not in item:
            continue
        entries = item[field]
        if entries is None:
            continue
        if not isinstance(entries, list):
            raise ValidationError(f"{field} must be an array or null")
        total += len(entries)
    return total


# ── Batch envelope and request preparation ─────────────────────────────────

def build_batch_envelope(items: Sequence[Mapping[str, Any]], *,
                         mode: str = "replace",
                         sent_at: str | None = None) -> dict:
    """Build and minimally validate the §4.1 batch envelope.

    Reconcile items are normalized by :func:`build_reconcile_digest` before
    they reach this function when sent through the client.  For every mode an
    item needs ``externalId`` and a positive ``revision``.
    """
    mode = _validate_mode(mode)
    if not isinstance(items, Sequence) or isinstance(items, (str, bytes)):
        raise ValidationError("items must be an array")
    if not items:
        raise ValidationError("a batch requires at least one item")
    normalized_items = []
    for item in items:
        normalized_items.append(copy.deepcopy(_validate_item_identity(item)))
    timestamp = _utc_now() if sent_at is None else _validate_timestamp(
        sent_at, label="sentAt")
    return {
        "apiVersion": API_VERSION,
        "mode": mode,
        "sentAt": timestamp,
        "items": normalized_items,
    }


def check_batch_limits(envelope: Mapping[str, Any], body: bytes) -> None:
    """Enforce the contract §8 limits before a request is sent."""
    mode = envelope.get("mode")
    if mode not in BATCH_LIMITS:
        raise ValidationError(f"unknown batch mode {mode!r}")
    limits = BATCH_LIMITS[mode]
    items = envelope.get("items") or []
    if len(items) > limits["items"]:
        raise BatchLimitError(
            f"{mode} batch has {len(items)} items; limit is {limits['items']}")
    total_media = 0
    for item in items:
        count = _media_reference_count(item)
        if count > limits["media_per_item"]:
            raise BatchLimitError(
                f"item {item.get('externalId')!r} has {count} media references; "
                f"limit is {limits['media_per_item']}")
        total_media += count
    if total_media > limits["media"]:
        raise BatchLimitError(
            f"{mode} batch has {total_media} media references; limit is "
            f"{limits['media']}")
    if len(body) > limits["bytes"]:
        raise BatchLimitError(
            f"{mode} body is {len(body)} bytes; limit is {limits['bytes']}")


@dataclass(frozen=True)
class PreparedRequest:
    method: str
    url: str
    headers: dict
    body: bytes
    body_hash: str
    envelope: dict


def _running_under_tests() -> bool:
    if os.environ.get("MCP_TEST_ISOLATION") == "1":
        return True
    if os.environ.get("PYTEST_CURRENT_TEST"):
        return True
    if "unittest" in sys.modules:
        return True
    argv = getattr(sys, "orig_argv", None) or sys.argv
    for argument in argv:
        name = Path(str(argument)).name
        if name in {"unittest", "pytest"} or name.startswith("pytest"):
            return True
    return False


def _urllib_transport(timeout: float):
    def transport(method: str, url: str, headers: Mapping[str, str],
                  body: bytes | None) -> tuple[int, Mapping[str, str], bytes]:
        request = urllib.request.Request(
            url, data=body, headers=dict(headers), method=method)
        try:
            with urllib.request.urlopen(request, timeout=timeout) as response:
                return response.status, dict(response.headers), response.read()
        except urllib.error.HTTPError as error:
            try:
                payload = error.read()
            except Exception:
                payload = b""
            return error.code, dict(error.headers or {}), payload
        except urllib.error.URLError as error:
            raise IngestionError(f"ingestion request failed: {error.reason}") from error
        except (TimeoutError, OSError) as error:
            # A read timeout is a socket error, not a URLError: name it the same
            # way so a caller can tell "no answer" from a rejected request.
            raise IngestionError(f"ingestion request failed: {error}") from error

    return transport


Transport = Callable[[str, str, Mapping[str, str], bytes | None],
                     tuple[int, Mapping[str, str], bytes]]


def build_reconcile_digest(items: Iterable[Mapping[str, Any]]) -> list[dict]:
    """Normalize reconcile items to ``{externalId, revision, semanticHash}``.

    A digest item may carry ``semanticHash`` directly or be a full item whose
    semantic hash is computed with transport URLs excluded (contract §4.4).
    """
    if isinstance(items, (str, bytes)) or isinstance(items, Mapping):
        raise ValidationError("reconcile items must be an array")
    digest = []
    seen: set[str] = set()
    for item in items:
        _validate_item_identity(item)
        external_id = item["externalId"]
        if external_id in seen:
            raise ValidationError(f"duplicate reconcile item {external_id!r}")
        seen.add(external_id)
        if item.get("semanticHash") is not None:
            digest_value = _normalize_hash(
                item["semanticHash"], label="semanticHash")
        else:
            digest_value = semantic_item_hash(item)
        digest.append({
            "externalId": external_id,
            "revision": item["revision"],
            "semanticHash": digest_value,
        })
    return digest


def compare_reconcile(digest_items: Iterable[Mapping[str, Any]],
                      platform_items: Iterable[Mapping[str, Any]], *,
                      site_id: str | None = None,
                      source: str | None = None,
                      generated_at: str | None = None) -> dict:
    """Compute the §4.4 difference report from a digest and platform state.

    Missing/stale/ahead/extra follow the contract.  ``extra`` items are only
    reported: nothing is deleted or withdrawn.  This function is pure.
    """
    digest = build_reconcile_digest(digest_items)
    if isinstance(platform_items, (str, bytes)) or isinstance(platform_items, Mapping):
        raise ValidationError("platform items must be an array")
    platform: dict[str, dict] = {}
    for entry in platform_items:
        if not isinstance(entry, Mapping):
            raise ValidationError("each platform item must be an object")
        external_id = entry.get("externalId")
        if not isinstance(external_id, str) or not external_id.strip():
            raise ValidationError("platform items require a non-empty externalId")
        if external_id in platform:
            raise ValidationError(f"duplicate platform item {external_id!r}")
        revision = entry.get("revision")
        if (not isinstance(revision, int) or isinstance(revision, bool)
                or revision <= 0):
            raise ValidationError("platform items require a positive integer revision")
        semantic = entry.get("semanticHash")
        if semantic is not None:
            semantic = _normalize_hash(semantic, label="platform semanticHash")
        platform[external_id] = {
            "externalId": external_id,
            "revision": revision,
            "semanticHash": semantic,
            "availability": entry.get("availability"),
        }

    missing: list[dict] = []
    stale: list[dict] = []
    ahead: list[dict] = []
    matching = 0
    mentioned: set[str] = set()
    for item in digest:
        external_id = item["externalId"]
        mentioned.add(external_id)
        current = platform.get(external_id)
        if current is None:
            missing.append({
                "externalId": external_id,
                "revision": item["revision"],
            })
            continue
        if current["revision"] < item["revision"]:
            stale.append({
                "externalId": external_id,
                "digestRevision": item["revision"],
                "platformRevision": current["revision"],
            })
            continue
        if current["revision"] > item["revision"]:
            ahead.append({
                "externalId": external_id,
                "digestRevision": item["revision"],
                "platformRevision": current["revision"],
            })
            continue
        if (current["semanticHash"] is not None
                and current["semanticHash"] != item["semanticHash"]):
            stale.append({
                "externalId": external_id,
                "digestRevision": item["revision"],
                "platformRevision": current["revision"],
            })
            continue
        matching += 1

    extra = [
        {
            "externalId": external_id,
            "platformRevision": entry["revision"],
            "availability": entry["availability"],
        }
        for external_id, entry in sorted(platform.items())
        if external_id not in mentioned
    ]
    report = {
        "siteId": site_id,
        "source": source,
        "generatedAt": (generated_at if generated_at is not None
                        else _utc_now()),
        "counts": {
            "digestItems": len(digest),
            "platformItems": len(platform),
            "matching": matching,
            "missing": len(missing),
            "stale": len(stale),
            "ahead": len(ahead),
            "extra": len(extra),
        },
        "missing": missing,
        "stale": stale,
        "ahead": ahead,
        "extra": extra,
    }
    return report


# ── Unified source-side revision ledger ────────────────────────────────────

_REVISION_SCHEMA = """
CREATE TABLE IF NOT EXISTS ingestion_revisions (
    site_id        TEXT NOT NULL,
    source         TEXT NOT NULL,
    external_id    TEXT NOT NULL,
    revision       INTEGER NOT NULL CHECK (revision > 0),
    semantic_hash  TEXT NOT NULL,
    kind           TEXT NOT NULL,
    withdrawn      INTEGER NOT NULL DEFAULT 0 CHECK (withdrawn IN (0, 1)),
    recorded_at    TEXT NOT NULL,
    PRIMARY KEY (site_id, source, external_id, revision)
)
"""


class RevisionLedger:
    """Unified revision sequence stored in a caller-provided SQLite connection.

    The ledger is source-side bookkeeping for one ``(siteId, source)`` scope:
    content, media-only and withdrawal/tombstone changes all advance the same
    positive integer sequence per ``externalId``.  Gaps are allowed when an
    explicit higher revision is recorded; backward or duplicate revisions are
    refused.  The caller owns the connection and its transaction.
    """

    def __init__(self, conn: sqlite3.Connection, *, site_id: str,
                 source: str = DEFAULT_SOURCE):
        if conn is None:
            raise ValidationError("RevisionLedger requires a passed connection")
        if not isinstance(site_id, str) or not site_id.strip():
            raise ValidationError("site_id is required")
        if not isinstance(source, str) or not source.strip():
            raise ValidationError("source is required")
        self.conn = conn
        self.site_id = site_id
        self.source = source
        self.conn.execute(_REVISION_SCHEMA)

    def _row_to_dict(self, row) -> dict | None:
        if row is None:
            return None
        if isinstance(row, sqlite3.Row):
            record = dict(row)
        elif isinstance(row, Mapping):
            record = dict(row)
        else:
            keys = (
                "site_id", "source", "external_id", "revision",
                "semantic_hash", "kind", "withdrawn", "recorded_at",
            )
            record = dict(zip(keys, row))
        record["withdrawn"] = bool(record.get("withdrawn"))
        return record

    def current(self, external_id: str) -> dict | None:
        """Latest recorded revision for ``external_id``, or ``None``."""
        row = self.conn.execute(
            """SELECT site_id, source, external_id, revision, semantic_hash,
                      kind, withdrawn, recorded_at
               FROM ingestion_revisions
               WHERE site_id=? AND source=? AND external_id=?
               ORDER BY revision DESC LIMIT 1""",
            (self.site_id, self.source, external_id),
        ).fetchone()
        return self._row_to_dict(row)

    def get(self, external_id: str, revision: int) -> dict | None:
        """One specific recorded revision, or ``None``."""
        row = self.conn.execute(
            """SELECT site_id, source, external_id, revision, semantic_hash,
                      kind, withdrawn, recorded_at
               FROM ingestion_revisions
               WHERE site_id=? AND source=? AND external_id=? AND revision=?""",
            (self.site_id, self.source, external_id, revision),
        ).fetchone()
        return self._row_to_dict(row)

    def history(self, external_id: str) -> list[dict]:
        """Every recorded revision for ``external_id`` in ascending order."""
        rows = self.conn.execute(
            """SELECT site_id, source, external_id, revision, semantic_hash,
                      kind, withdrawn, recorded_at
               FROM ingestion_revisions
               WHERE site_id=? AND source=? AND external_id=?
               ORDER BY revision ASC""",
            (self.site_id, self.source, external_id),
        ).fetchall()
        return [self._row_to_dict(row) for row in rows]

    def next_revision(self, external_id: str) -> int:
        """The next revision (current + 1); records nothing."""
        if not isinstance(external_id, str) or not external_id.strip():
            raise ValidationError("externalId is required")
        current = self.current(external_id)
        return 1 if current is None else current["revision"] + 1

    def record(self, external_id: str, *, semantic_hash: str,
               revision: int | None = None, kind: str = "content",
               withdrawn: bool = False,
               recorded_at: str | None = None) -> dict:
        """Append a revision to the unified sequence.

        With ``revision=None`` the next revision is allocated.  An explicit
        revision must be a positive integer strictly greater than the current
        one (gaps are allowed).  Nothing is committed here.
        """
        if not isinstance(external_id, str) or not external_id.strip():
            raise ValidationError("externalId is required")
        semantic = _normalize_hash(semantic_hash, label="semantic_hash")
        if kind not in REVISION_KINDS:
            raise ValidationError(
                f"invalid revision kind {kind!r}; expected one of "
                f"{', '.join(REVISION_KINDS)}")
        if not isinstance(withdrawn, bool):
            raise ValidationError("withdrawn must be a boolean")
        current = self.current(external_id)
        if revision is None:
            revision = 1 if current is None else current["revision"] + 1
        else:
            if (not isinstance(revision, int) or isinstance(revision, bool)
                    or revision <= 0):
                raise RevisionError("revision must be a positive integer")
            if current is not None and revision <= current["revision"]:
                raise RevisionError(
                    f"revision {revision} for {external_id!r} is not greater "
                    f"than current revision {current['revision']}")
        timestamp = _utc_now() if recorded_at is None else _validate_timestamp(
            recorded_at, label="recorded_at")
        try:
            self.conn.execute(
                """INSERT INTO ingestion_revisions
                   (site_id, source, external_id, revision, semantic_hash,
                    kind, withdrawn, recorded_at)
                   VALUES (?,?,?,?,?,?,?,?)""",
                (self.site_id, self.source, external_id, revision, semantic,
                 kind, 1 if withdrawn else 0, timestamp),
            )
        except sqlite3.IntegrityError as exc:
            raise RevisionError(
                f"revision {revision} for {external_id!r} already exists") from exc
        return self.get(external_id, revision)

    def record_item(self, item: Mapping[str, Any], *, revision: int | None = None,
                    kind: str | None = None,
                    recorded_at: str | None = None) -> dict:
        """Record a full/replace item using its semantic hash and revision.

        If the item carries no revision, the ledger assigns the next one.
        ``withdrawn: true`` defaults the kind to ``withdrawal``; otherwise an
        omitted kind is ``content`` (pass ``kind="media"`` for a media-only
        change).  The returned record includes the revision used.
        """
        if not isinstance(item, Mapping):
            raise ValidationError("each item must be an object")
        external_id = item.get("externalId")
        if not isinstance(external_id, str) or not external_id.strip():
            raise ValidationError("each item requires a non-empty externalId")
        if "withdrawn" in item and not isinstance(item["withdrawn"], bool):
            raise ValidationError("withdrawn must be a boolean")
        item_revision = item.get("revision")
        if revision is not None and item_revision is not None and revision != item_revision:
            raise RevisionError(
                "revision argument and item revision disagree")
        chosen_revision = revision if revision is not None else item_revision
        if chosen_revision is None:
            chosen_revision = self.next_revision(external_id)
        if (not isinstance(chosen_revision, int) or isinstance(chosen_revision, bool)
                or chosen_revision <= 0):
            raise RevisionError("revision must be a positive integer")
        withdrawn = item.get("withdrawn") is True
        if kind is None:
            kind = "withdrawal" if withdrawn else "content"
        # The declared item carries the revision even when the caller omitted
        # it and the ledger assigned it, so the semantic hash matches the wire.
        semantic_item = copy.deepcopy(dict(item))
        semantic_item["revision"] = chosen_revision
        semantic = semantic_item_hash(semantic_item)
        record = self.record(
            external_id,
            semantic_hash=semantic,
            revision=chosen_revision,
            kind=kind,
            withdrawn=withdrawn,
            recorded_at=recorded_at,
        )
        result = dict(record)
        result["semanticHash"] = result.pop("semantic_hash")
        result["externalId"] = result.pop("external_id")
        return result

    def reconcile_items(self) -> list[dict]:
        """Latest ``{externalId, revision, semanticHash}`` for every item."""
        rows = self.conn.execute(
            """SELECT r.external_id, r.revision, r.semantic_hash
               FROM ingestion_revisions r
               JOIN (
                   SELECT external_id, MAX(revision) AS max_revision
                   FROM ingestion_revisions
                   WHERE site_id=? AND source=?
                   GROUP BY external_id
               ) latest
               ON latest.external_id = r.external_id
               AND latest.max_revision = r.revision
               WHERE r.site_id=? AND r.source=?
               ORDER BY r.external_id ASC""",
            (self.site_id, self.source, self.site_id, self.source),
        ).fetchall()
        result = []
        for row in rows:
            if isinstance(row, sqlite3.Row):
                external_id, revision, semantic = (
                    row["external_id"], row["revision"], row["semantic_hash"])
            else:
                external_id, revision, semantic = row[0], row[1], row[2]
            result.append({
                "externalId": external_id,
                "revision": revision,
                "semanticHash": semantic,
            })
        return result


# ── Dry-run-first batch client ─────────────────────────────────────────────

class IngestionClient:
    """Client for the Step 11 ``/api/ingest/v1`` batch surface.

    ``dry_run`` defaults to ``True``.  A live write (a non-reconcile batch with
    ``dry_run=False``) is refused. Use submit_reviewed_replace for an
    explicitly approved, byte-identical dry run.
    Reconcile is read-only on the platform and is allowed under
    tests.  Pass ``transport`` to avoid network I/O in tests; ``ledger`` is
    optional and is only read by :meth:`reconcile` when no items are given.
    """

    def __init__(self, site_id: str, token: str, *,
                 base_url: str = DEFAULT_API_BASE,
                 source: str = DEFAULT_SOURCE,
                 transport: Transport | None = None,
                 timeout: float = DEFAULT_TIMEOUT,
                 ledger: RevisionLedger | None = None):
        if not isinstance(site_id, str) or not site_id.strip():
            raise ValidationError("a named siteId is required")
        if not isinstance(token, str) or not token.strip():
            raise ValidationError("an authorization token is required")
        if not isinstance(base_url, str) or not base_url.strip():
            raise ValidationError("base_url is required")
        self.site_id = site_id
        self.token = token
        self.base_url = base_url.rstrip("/")
        self.source = source
        self.timeout = timeout
        self.ledger = ledger
        if ledger is not None and ledger.site_id != site_id:
            raise ValidationError(
                "ledger site_id does not match the client site_id")
        self._transport = transport or _urllib_transport(timeout)

    def _refuse_live_write(self) -> None:
        raise LiveWriteRefused("Live replacement requires a reviewed dry-run receipt")

    def submit_reviewed_replace(self, items, *, sent_at, receipt, missing_by_id=None):
        """Send only the exact replacement validated for this site and source.

        ``missing_by_id`` maps externalId to the projection's missing reasons,
        which explain an adopt-clear (owner D2)."""
        missing_by_id = missing_by_id or {}
        if _running_under_tests() or self.base_url != DEFAULT_API_BASE or not sent_at:
            raise LiveWriteRefused("Live replacement disabled")
        request = self.prepare(items, mode="replace", dry_run=True, sent_at=sent_at)
        if (receipt.get("dryRun") is not True or receipt.get("siteId") != self.site_id
                or receipt.get("source") != self.source or receipt.get("mode") != "replace"
                or receipt.get("bodyHash") != request.body_hash
                or len(receipt.get("items", [])) != len(items) or not items):
            raise LiveWriteRefused("Dry run does not match request")
        for item, result in zip(items, receipt["items"]):
            media = item.get("media", []) + item.get("constructionUpdates", [])
            decisions = result.get("media", [])
            if (item.get("withdrawn") or result.get("externalId") != item["externalId"]
                    or result.get("outcome") != "accepted"
                    or not warnings_acceptable(result.get("warnings"),
                                               missing_by_id.get(item["externalId"]))
                    or result.get("reason") or result.get("wouldWriteRevision") != item["revision"]
                    or result.get("semanticHash") != semantic_item_hash(item)
                    or sorted(m["sha256"] for m in media) != sorted(m["sha256"] for m in decisions)
                    or any(m.get("outcome") != "accepted" or m.get("reason") for m in decisions)):
                raise LiveWriteRefused("Unclean item or media receipt")
        return self._send(PreparedRequest(
            method=request.method, url=request.url.removesuffix("?dry_run=true"),
            headers=request.headers, body=request.body, body_hash=request.body_hash,
            envelope=request.envelope))

    def prepare(self, items: Sequence[Mapping[str, Any]], *,
                mode: str = "replace", dry_run: bool = True,
                sent_at: str | None = None) -> PreparedRequest:
        """Build the signed request without sending it.

        Live write refusal also happens here, before any transport call.  For
        reconcile the items are normalized to the digest shape and no
        ``dry_run`` query is added: reconcile already writes nothing.
        """
        mode = _validate_mode(mode)
        if not isinstance(dry_run, bool):
            raise ValidationError("dry_run must be a boolean")
        if mode == "reconcile":
            normalized_items = build_reconcile_digest(items)
            query = ""
        else:
            if not dry_run:
                self._refuse_live_write()
            normalized_items = items
            query = "?dry_run=true" if dry_run else ""
        envelope = build_batch_envelope(
            normalized_items, mode=mode, sent_at=sent_at)
        body = canonical_bytes(envelope)
        check_batch_limits(envelope, body)
        digest = hashlib.sha256(body).hexdigest()
        site_path = urllib.parse.quote(self.site_id, safe="")
        url = f"{self.base_url}/sites/{site_path}/batches{query}"
        headers = {
            "User-Agent": "srv-content-platform/1.0 (ingestion client)",
            "Authorization": f"Bearer {self.token}",
            "Content-Type": "application/json",
            "Accept": "application/json",
            "X-Ingest-SHA256": digest,
        }
        return PreparedRequest(
            method="POST", url=url, headers=headers, body=body,
            body_hash=digest, envelope=envelope)

    def _send(self, prepared: PreparedRequest) -> dict:
        status, _headers, response_body = self._transport(
            prepared.method, prepared.url, dict(prepared.headers),
            prepared.body)
        text = (response_body.decode("utf-8")
                if isinstance(response_body, (bytes, bytearray))
                else str(response_body or "{}"))
        try:
            payload = json.loads(text) if text.strip() else {}
        except ValueError:
            payload = {"message": text}
        if status >= 400:
            code = payload.get("code") if isinstance(payload, dict) else None
            message = (payload.get("message") or payload.get("error")
                       if isinstance(payload, dict) else None) or "request failed"
            raise IngestionAPIError(status, code, str(message), payload)
        if not isinstance(payload, dict):
            raise IngestionAPIError(
                status, None, "response was not a JSON object", payload)
        return payload

    def submit(self, items: Sequence[Mapping[str, Any]], *,
               mode: str = "replace", dry_run: bool = True,
               sent_at: str | None = None) -> dict:
        """Submit a batch; default is a dry run that writes nothing."""
        prepared = self.prepare(
            items, mode=mode, dry_run=dry_run, sent_at=sent_at)
        return self._send(prepared)

    def dry_run(self, items: Sequence[Mapping[str, Any]], *,
                mode: str = "replace", sent_at: str | None = None) -> dict:
        """Submit with ``dry_run=true`` and return the per-item receipts.

        A dry run writes nothing, so a transport failure (timeout, dropped
        connection) is retried; a live send never is.
        """
        attempts = 3
        for attempt in range(attempts):
            try:
                return self.submit(
                    items, mode=mode, dry_run=True, sent_at=sent_at)
            except IngestionAPIError:
                raise
            except IngestionError:
                if attempt == attempts - 1:
                    raise
        raise AssertionError("unreachable")

    def reconcile(self, items: Sequence[Mapping[str, Any]] | None = None, *,
                  sent_at: str | None = None) -> dict:
        """Send a weekly digest and return the platform difference report.

        With ``items=None`` the attached ledger's latest items are used.
        Reconcile writes nothing on the platform and never withdraws extras.
        """
        if items is None:
            if self.ledger is None:
                raise ValidationError(
                    "reconcile requires items or an attached RevisionLedger")
            items = self.ledger.reconcile_items()
        prepared = self.prepare(
            items, mode="reconcile", dry_run=False, sent_at=sent_at)
        payload = self._send(prepared)
        report = payload.get("report")
        if not isinstance(report, dict):
            raise IngestionError("reconcile response is missing the report")
        return report


__all__ = [
    "API_VERSION",
    "DEFAULT_API_BASE",
    "DEFAULT_SOURCE",
    "MODES",
    "WRITE_MODES",
    "BATCH_LIMITS",
    "REVISION_KINDS",
    "IngestionError",
    "ValidationError",
    "BatchLimitError",
    "LiveWriteRefused",
    "RevisionError",
    "IngestionAPIError",
    "PreparedRequest",
    "canonical_json",
    "canonical_bytes",
    "sha256_canonical",
    "body_hash",
    "semantic_item_payload",
    "semantic_item_hash",
    "semantic_hash",
    "build_batch_envelope",
    "check_batch_limits",
    "build_reconcile_digest",
    "compare_reconcile",
    "RevisionLedger",
    "IngestionClient",
]
