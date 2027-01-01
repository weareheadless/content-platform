# -*- coding: utf-8 -*-
"""Typed facts: a price is an amount *with a basis*, an area has a *scope*.

The catalogue's extracted fields are strings and numbers without a type. That is
enough to render a sentence and not enough to compare two observations, which is
how the same catalogue ended up with:

- a "price" that was a deposit or a per-m² rate,
- an area range that unioned a parking space with a penthouse
  (`real-aurora` 2.44–188.35 m², `aurora-towers` 10.8–324 m²),
- a "conflict" between `68` and `68.0`,
- a delivery month in the past presented as a finished building.

This module gives each fact a small, explicit type. It is pure: it reads the
payload the extractor already produced and returns typed facts plus the reasons a
fact is not usable. It does not extract, fetch, write or call a model.

The types are deliberately conservative. A value whose currency was not stated
is `currency_unknown`, not MXN. An area whose scope was not stated is
`unspecified`, not "built". An observation that only differs by float
representation is equivalent, not a conflict.
"""
from __future__ import annotations

import hashlib
import json
import math
import re
from dataclasses import dataclass
from datetime import datetime

from . import normalize

FACTS_VERSION = "typed-facts-1"
READING_VERSION = "listing-reading-1"
READING_ACTIONS = ("value", "withhold")

# Fields a settled reading may override on the resolved payload. Price and
# currency are deliberately excluded: they carry basis and currency risk and
# belong to the audited correction path (WP3), not to a size/bedroom reading.
#
# This is an ordered tuple, not a set. `resolve_facts` emits `unresolved` and
# `applied_readings` in this order, and both lists are review-identity material:
# iterating a set made their order depend on the process's string-hash seed, so
# the same evidence produced a different review hash in a different process and
# a stored approval stopped authorizing its own listing.
#
# The exact sequence is the one the catalogue's approved prompt-4 decisions were
# taken under (measured from their stored packets), so making the order fixed did
# not re-key 108 live approvals. It carries no other meaning: it is arbitrary but
# constant, and *changing it re-keys every stored review decision*. Append a new
# field; never reorder these.
RESOLVED_FIELDS = (
    "bedrooms_max", "size_m2_min", "lot_area_m2_min", "garage_spaces",
    "size_m2_max", "lot_area_m2_max", "bedrooms_min", "bathrooms",
)
READABLE_FIELDS = frozenset(RESOLVED_FIELDS)

# Non-numeric listing claims a reviewed omission may withhold through the same
# evidence-bound `fact_readings` history. They have no numeric value and never
# enter `resolve_facts`; their payload projections are cleared on read. The
# names on the left are accepted omission/dispute spellings; the values are the
# withholding row actually stored. `listing_type` and `sale_class` are one
# classification projection (`WITHHOLDING_GROUPS`).
WITHHOLDABLE_FIELDS = frozenset({"delivery", "listing_type", "sale_class"})
WITHHOLDING_TARGETS = {
    "delivery_status": "delivery",
    "delivery.planned": "delivery",
    "status": "listing_type",
    "listing_type_evidence": "listing_type",
    "listing_type_conflicts": "listing_type",
    "sale_class_evidence": "sale_class",
}
WITHHOLDING_GROUPS = {
    "delivery": "delivery",
    "listing_type": "listing_type",
    "sale_class": "listing_type",
}
WITHHOLDING_PROJECTIONS = {
    "delivery": {
        "development": ("delivery", "delivery_status"),
        "typed_facts": ("delivery",),
    },
    "listing_type": {
        "development": ("status", "listing_type"),
        "structured": ("listing_type", "listing_type_evidence",
                       "listing_type_conflicts", "sale_class",
                       "sale_class_evidence"),
    },
}
REVIEW_WITHHOLD_FIELDS = (
    READABLE_FIELDS | WITHHOLDABLE_FIELDS | frozenset(WITHHOLDING_TARGETS)
)


def withholding_target_name(name: str) -> str | None:
    """Canonical withholding row name for a reviewer-facing field name."""
    key = str(name or "").strip().casefold().replace(" ", "_").replace("-", "_")
    if not key:
        return None
    if key in WITHHOLDABLE_FIELDS:
        return key
    return WITHHOLDING_TARGETS.get(key)


def withholding_group(name: str) -> str:
    """The projection group a stored withholding row belongs to."""
    target = withholding_target_name(name) or str(name or "").strip().casefold()
    return WITHHOLDING_GROUPS.get(target, target)


def withholding_overridden(structured: dict | None, group: str) -> bool:
    """Whether an explicit operator override exists for this projection group."""
    overrides = structured.get("manual_fact_overrides") \
        if isinstance(structured, dict) else None
    if not isinstance(overrides, dict):
        return False
    names = ("delivery", "delivery_status") \
        if group == "delivery" else ("listing_type", "sale_class", "status")
    return any(
        isinstance(overrides.get(name), dict)
        and overrides[name].get("value") is not None
        for name in names
    )


def active_withholding_groups(dev_slug: str | None, *,
                              documents: list[dict] | None = None,
                              mapping_revision: int | None = None,
                              manifest_hash: str | None = None) -> dict[str, dict]:
    """Current reviewed withholding rows for non-numeric listing projections.

    Read-only and additive: a missing table, un-migrated `action` column or
    missing evidence metadata withholds nothing. Freshness uses the same
    document, mapping and source-manifest checks as numeric readings, so a
    changed source makes the withholding inapplicable instead of stale.
    """
    slug = str(dev_slug or "").strip()
    if not slug:
        return {}
    try:
        from . import db  # local: keeps `facts` importable without a database
        active = db.get_active_fact_readings(slug)
    except Exception:  # noqa: BLE001 - additive table/legacy process
        return {}
    candidates = []
    for reading in (active or {}).values():
        if not isinstance(reading, dict):
            continue
        if str(reading.get("action") or "value").strip() != "withhold":
            continue
        field_name = str(reading.get("field_name") or "")
        if withholding_target_name(field_name) is None:
            continue
        if str(reading.get("scope") or "development").strip() != "development":
            continue
        candidates.append(reading)
    if not candidates:
        return {}
    try:
        from . import dispute_corrections
        if documents is None:
            documents = db.get_documents(slug)
        documents_by_id = {
            str(document.get("drive_file_id")): document
            for document in documents if document.get("drive_file_id")
        }
        if mapping_revision is None:
            mapping = db.get_current_drive_mapping(slug) or {}
            mapping_revision = mapping.get("revision")
        if manifest_hash is None:
            manifest_hash = dispute_corrections.source_manifest_hash(slug)
    except Exception:  # noqa: BLE001 - missing metadata withholds nothing
        return {}
    result: dict[str, dict] = {}
    for reading in candidates:
        current, _reason = db.fact_reading_is_current(
            reading, documents_by_id=documents_by_id,
            mapping_revision=mapping_revision,
            source_manifest_hash=manifest_hash,
        )
        if not current:
            continue
        group = withholding_group(str(reading.get("field_name") or ""))
        if group and group not in result:
            result[group] = reading
    return result

# Scopes a settled reading may be written at. The coarse `SCOPES` enums plus the
# concrete typologies `observation_scope` derives, so a typology reading can be
# stored without being applied to the development field. `unknown` is not a
# settled scope and is refused.
READING_SCOPES = (
    "development", "typology", "unit", "project",
    "studio", "1_bed", "2_bed", "3_bed", "4_bed", "penthouse", "inventory",
)

# The other half of a min/max pair. A stored bound cannot invert the range its
# active companion already fixes.
BOUND_COMPANIONS = {
    "size_m2_min": "size_m2_max", "size_m2_max": "size_m2_min",
    "lot_area_m2_min": "lot_area_m2_max", "lot_area_m2_max": "lot_area_m2_min",
    "bedrooms_min": "bedrooms_max", "bedrooms_max": "bedrooms_min",
}

PRICE_BASES = ("total", "monthly", "deposit", "per_m2", "unknown")
AREA_KINDS = ("interior", "built", "total", "terrace", "lot", "parking", "unspecified")
SCOPES = ("development", "typology", "unit", "project")

# What an amount *is*, decided once from the amount text and its distinct
# amounts (S11). Every consumer used to re-infer this from the display string,
# which is how 24 starting prices were published as exact asking prices.
PRICE_SHAPES = ("exact", "from", "range", "on_request", "unknown")

# What the listing row is selling. Listing identity, not configuration: a unit
# is one home of a parent development, and a unit can never publish the
# project's price.
SUBJECT_KINDS = ("development", "unit")

# A qualifier is only a qualifier when it introduces the amount. `from` in
# ordinary prose ("From the developer") is not a price shape.
_FROM_QUALIFIER_RE = re.compile(
    r"(?i)(?:^|[\s(])(?:from|desde|starting\s+at|starts\s+at|a\s+partir\s+de)"
    r"\s*[$€]?\s*\d"
)
_PRICE_ON_REQUEST_RE = re.compile(
    r"(?i)\b(?:price\s+on\s+request|on\s+request|call\s+for\s+price|poa|"
    r"precio\s+a\s+consultar|precio\s+bajo\s+consulta|consultar\s+precio|"
    r"a\s+consultar|por\s+consultar)\b"
)

# Which observation scopes can describe which subject. A development price sheet
# describes the project; one unit's asking price describes that unit. Anything
# else is rejected by name (`subject_scope_mismatch`), never silently preferred.
_TYPOLOGY_SCOPES = frozenset({
    "typology", "studio", "1_bed", "2_bed", "3_bed", "4_bed", "penthouse",
})
_PRICE_SCOPES_FOR_SUBJECT = {
    "unit": frozenset({"unit"}),
    "development": frozenset({"development", "project", "inventory"}) | _TYPOLOGY_SCOPES,
}

# Precedence among *compatible* observations. Which document a price is quoted
# from is unchanged (the preferred price sheet first); the resolver only refuses
# an amount whose subject does not match, it does not invent a new order.
_PRICE_SOURCE_ORDER = {
    "price_list": 0, "availability_map": 1, "brochure": 2,
    "technical_specs": 3, "operator": 4,
}

# A scope that could not be proved from the source. It is deliberately *not*
# "development": guessing a filename into development scope is how a studio and
# a one-bedroom were majority-voted into one unit (`maia`).
SCOPE_UNKNOWN = "unknown"

# What a classified difference can be. `range` is a *compatible* range across
# proven distinct unit types; `scope_unknown` is the honest "cannot tell" state,
# which is never resolved by picking a value.
CONFLICT_STATUSES = ("equivalent", "range", "conflict", "scope_unknown")

# Localised revisions of one document are one witness, not two corroborating
# ones. These filename tokens are dropped before comparing document identity.
_LOCALE_TOKENS = {
    "en", "eng", "english", "ingles", "inglés",
    "es", "esp", "spanish", "espanol", "español",
}

# A price/area ratio beyond this is not a product range, it is two different
# things in one field. 8x still allows a studio-to-penthouse spread.
MAX_AREA_SPREAD = 8.0
# A "unit" smaller than this is a parking space, a storage room or a parse error.
MIN_PLAUSIBLE_UNIT_AREA = 15.0

_PRICE_BASIS_PATTERNS = (
    ("per_m2", re.compile(
        r"(?i)(?:per|por|/)\s*m(?:2|²)\b|(?:usd|mxn|eur|cad)\s*/\s*m(?:2|²)\b")),
    ("deposit", re.compile(
        r"(?i)\b(deposit|dep[oó]sito|enganche|anticipo|down\s*payment)\b")),
    ("monthly", re.compile(
        r"(?i)\b(monthly|mensual|per\s*month|por\s*mes|/\s*mes|renta\s*mensual)\b")),
)


def _as_date(value) -> str | None:
    text = str(value or "").strip()
    if not text:
        return None
    try:
        return datetime.fromisoformat(text.replace("Z", "+00:00")).date().isoformat()
    except ValueError:
        return text[:10] if len(text) >= 10 else None


def _finite_number(value) -> float | None:
    """A finite number, or None. Booleans, NaN and infinity are not evidence."""
    if isinstance(value, bool):
        return None
    try:
        number = float(value)
    except (TypeError, ValueError):
        return None
    return number if math.isfinite(number) else None


def _is_non_finite_number(value) -> bool:
    """A real float/int that is NaN or infinity, as opposed to a string."""
    if isinstance(value, bool):
        return False
    if not isinstance(value, (int, float)):
        return False
    return not math.isfinite(float(value))


def values_equal(left, right, *, rel: float = 1e-9, absolute: float = 1e-9) -> bool:
    """Typed numeric equality: `68` equals `68.0`; `68` does not equal `68.5`.

    A boolean is not a number and a non-finite value is not comparable, so both
    fall back to a literal comparison instead of a coerced one.
    """
    if left is None or right is None:
        return left is right
    if _is_non_finite_number(left) or _is_non_finite_number(right):
        return False
    left_number = _finite_number(left)
    right_number = _finite_number(right)
    if left_number is not None or right_number is not None:
        if left_number is None or right_number is None:
            return False
        return abs(left_number - right_number) <= max(
            absolute, rel * max(abs(left_number), abs(right_number))
        )
    return str(left).strip() == str(right).strip()


def reading_hash(record: dict) -> str:
    """Stable fingerprint of a settled reading.

    The same field, scope, value, source and quote is the same reading; asking
    again must not create a second row or call the model again. Evidence
    identity — the source content hash, locator hash, mapping revision and the
    review input that produced it — is folded in when present, so a reading is
    not silently reused after its evidence moved. A record without those keys
    keeps its historical fingerprint.
    """
    material = {
        key: record.get(key)
        for key in ("dev_slug", "field_name", "scope", "value", "source_label",
                    "source_id", "source_quote", "reading_version")
    }
    for key in ("source_hash", "locator_hash", "mapping_revision", "review_input_hash"):
        value = record.get(key)
        if value not in (None, "", 0, {}):
            material[key] = value
    action = str(record.get("action") or "value").strip()
    if action and action != "value":
        # Withholdings are a different claim from a numeric value even when both
        # carry the same field, source and review identity. A value reading keeps
        # its historical fingerprint.
        material["action"] = action
    blob = json.dumps(material, sort_keys=True, ensure_ascii=False, default=str)
    return hashlib.sha256(blob.encode("utf-8")).hexdigest()


def reading_number(value) -> float | None:
    """A reading's value as a finite number, or None when it is not one."""
    return _finite_number(value)


def reading_value_error(field_name: str, scope: str, value) -> str | None:
    """Why a proposed reading value is not persistable, or None when it is.

    Field-specific typing lives here so the persistence boundary does not
    re-implement it: only a readable field, a settled scope and a finite,
    non-negative number can become a settled reading. An inverted min/max pair
    is checked by the caller against the reading's active companion.
    """
    if field_name not in READABLE_FIELDS:
        return f"field is not readable from a fact reading: {field_name!r}"
    if scope not in READING_SCOPES:
        return f"unsupported reading scope: {scope!r}"
    if isinstance(value, bool) or _finite_number(value) is None:
        return "a fact reading needs a finite numeric value"
    if float(value) < 0:
        return "a fact reading value cannot be negative"
    return None


# How a price's currency was determined. It is a provenance label, not a value:
# `stated_in_text` and `model` are evidence-backed, `default` is the legacy
# parser fallback (MXN) and `none` means nothing stated one.
# `operator` is evidence-backed: the value is explicitly recorded by an operator.
CURRENCY_SOURCES = ("stated_in_text", "model", "inferred", "default", "none", "operator")


@dataclass(frozen=True)
class PriceFact:
    raw: str | None
    minimum: float | None
    maximum: float | None
    currency: str | None
    currency_explicit: bool
    currency_source: str
    basis: str
    scope: str
    status: str
    subject: str | None = None
    source: str | None = None
    issued_at: str | None = None
    # A fact's date is evidence, never build time. When no source supplies one
    # the fact carries no date, so its fingerprint cannot move on its own.
    observed_at: str | None = None
    evidence: tuple = ()
    # S11: what the amount is (exact/from/range/...) and what it is about
    # (a development or one unit). Additive defaults keep every existing caller
    # working; a caller that never sets them gets the pre-S11 reading.
    shape: str = "unknown"
    subject_kind: str | None = None
    source_kind: str | None = None

    def as_dict(self) -> dict:
        return {
            "raw": self.raw,
            "min": self.minimum,
            "max": self.maximum,
            # The typed names. `min`/`max` stay for the existing callers.
            "amount_min": self.minimum,
            "amount_max": self.maximum,
            "currency": self.currency,
            "currency_explicit": self.currency_explicit,
            "currency_source": self.currency_source,
            "basis": self.basis,
            "scope": self.scope,
            "status": self.status,
            "shape": self.shape,
            "subject_kind": self.subject_kind,
            "source_kind": self.source_kind,
            "subject": self.subject,
            "source": self.source,
            "issued_at": self.issued_at,
            "observed_at": self.observed_at,
            "evidence": list(self.evidence),
        }


@dataclass(frozen=True)
class AreaFact:
    kind: str
    minimum: float | None
    maximum: float | None
    scope: str = "development"
    unit: str = "m2"
    source: str | None = None
    # Same rule as `PriceFact`: no evidence date, no date.
    observed_at: str | None = None

    def as_dict(self) -> dict:
        return {
            "kind": self.kind,
            "min": self.minimum,
            "max": self.maximum,
            "scope": self.scope,
            "unit": self.unit,
            "source": self.source,
            "observed_at": self.observed_at,
        }


def price_basis(raw: str | None, listing_type: str | None = None) -> str:
    """What the amount is for: a total asking price, a month, a deposit or m².

    The field contract (`price_range`) is an asking price, so a sale listing with
    no other token is `total`. A rental is `monthly`. Anything that names a
    different basis overrides both — a deposit must never be read as the price.
    """
    text = str(raw or "")
    for basis, pattern in _PRICE_BASIS_PATTERNS:
        if pattern.search(text):
            return basis
    if str(listing_type or "").strip().casefold() in {"rental", "rent", "for rent"}:
        return "monthly"
    # `price_range` is the asking price by contract (NORMALIZATION.md §5). A
    # missing listing type does not make that ambiguous; a stated different
    # basis above does.
    return "total"


def _currency_source(value, *, text_stated: bool,
                     currency: str | None) -> str:
    """Which rule established the currency: text, model, default or nothing.

    A caller that knows the source (`stated_in_text`, `model`, `default`,
    `none`) is believed. Otherwise a stated token in the text is
    `stated_in_text`; a supplied extraction currency is `model`; anything else
    is `none`. A parser default is never promoted to evidence.
    """
    evidence = str(value or "").strip().casefold()
    if evidence == "inferred":
        # A currency suffix added by the projection is not printed evidence.
        return evidence
    if text_stated:
        if evidence in {"model", "stated_in_text", "operator"}:
            return evidence
        return "stated_in_text"
    if evidence in CURRENCY_SOURCES:
        return evidence
    if currency:
        return "model"
    return "none"


def price_shape(raw, parsed: dict | None = None) -> str:
    """What an amount *is*: exact, from, range, on request, or unknown.

    Derived once here, from the amount text and the number of distinct amounts,
    so no consumer has to re-infer it:

    - two distinct amounts (`from 2M to 3M`, `2M - 3M`) are a ``range``;
    - a qualifier that introduces a single amount (`from`, `desde`,
      `a partir de`, `starting at`) is ``from``;
    - one amount is ``exact``;
    - an explicit "price on request" statement with no amount is
      ``on_request``;
    - nothing at all is ``unknown``.
    """
    text = str(raw or "").strip()
    if not text:
        return "unknown"
    parsed = parsed if isinstance(parsed, dict) else normalize.parse_price_range(text)
    low, high = parsed.get("min"), parsed.get("max")
    if not parsed.get("has_price") or (low is None and high is None):
        return "on_request" if _PRICE_ON_REQUEST_RE.search(text) else "unknown"
    if low is not None and high is not None and not values_equal(low, high):
        return "range"
    return "from" if _FROM_QUALIFIER_RE.search(text) else "exact"


def build_price_fact(raw, *, currency: str | None = None,
                     currency_evidence: str | None = None,
                     listing_type: str | None = None,
                     source: str | None = None, issued_at=None,
                     observed_at=None, subject: str | None = None,
                     scope: str = "development",
                     subject_kind: str | None = None,
                     source_kind: str | None = None) -> PriceFact:
    """One typed price observation from an extracted price string.

    `currency_evidence` is the *provenance* of the supplied `currency` (one of
    `CURRENCY_SOURCES`). Only a currency the text states or the model read is
    evidence-backed; a parser default leaves the status `currency_unknown` even
    when a currency string is present.

    `shape` is typed here and nowhere else (S11). `subject_kind` and
    `source_kind` label the observation so the resolver can refuse an amount
    whose scope cannot describe the listing's subject.

    `observed_at` is the date the *source* states or was last modified. It is
    never defaulted to the build clock: a fact without evidence of when it was
    observed carries no date, so the review identity of unchanged evidence
    cannot move between builds.
    """
    observed = observed_at
    text = str(raw or "").strip() or None
    shape = price_shape(text)
    if not text:
        return PriceFact(
            raw=None, minimum=None, maximum=None, currency=None,
            currency_explicit=False,
            currency_source=_currency_source(currency_evidence, text_stated=False,
                                             currency=None),
            basis="unknown", scope=scope,
            status="on_request", subject=subject, source=source,
            issued_at=_as_date(issued_at), observed_at=observed,
            shape=shape, subject_kind=subject_kind, source_kind=source_kind,
        )

    parsed = normalize.parse_price_range(text)
    basis = price_basis(text, listing_type)
    text_stated = bool(parsed.get("currency_explicit"))
    if not parsed.get("has_price"):
        return PriceFact(
            raw=text, minimum=None, maximum=None, currency=None,
            currency_explicit=text_stated,
            currency_source=_currency_source(currency_evidence,
                                             text_stated=text_stated,
                                             currency=None),
            basis=basis, scope=scope,
            status="unparsed", subject=subject, source=source,
            issued_at=_as_date(issued_at), observed_at=observed,
            shape=shape, subject_kind=subject_kind, source_kind=source_kind,
        )

    explicit_currency = str(currency or "").strip().upper() or None
    if explicit_currency in {None, "UNKNOWN"}:
        explicit_currency = None
    evidence = _currency_source(currency_evidence, text_stated=text_stated,
                                currency=explicit_currency)
    stated_currency = (str(parsed.get("currency") or "").upper() or None)
    if evidence == "model":
        # The model read the whole document; its currency wins over the token.
        resolved_currency = explicit_currency or (stated_currency if text_stated else None)
    elif evidence == "stated_in_text" or text_stated:
        resolved_currency = stated_currency
    else:
        # default/none: keep the string value for display but do not trust it.
        resolved_currency = explicit_currency or (stated_currency if text_stated else None)
    status = "stated"
    if resolved_currency is None or evidence not in ("stated_in_text", "model", "operator"):
        status = "currency_unknown"
    elif basis == "unknown":
        status = "basis_unknown"

    return PriceFact(
        raw=text,
        minimum=parsed.get("min"),
        maximum=parsed.get("max"),
        currency=resolved_currency,
        currency_explicit=evidence != "inferred" and bool(text_stated or explicit_currency),
        currency_source=evidence,
        basis=basis,
        scope=scope,
        status=status,
        subject=subject,
        source=source,
        issued_at=_as_date(issued_at),
        observed_at=observed,
        shape=shape,
        subject_kind=subject_kind,
        source_kind=source_kind,
    )


def build_area_fact(kind: str, minimum, maximum, *, scope: str = "development",
                    source: str | None = None, observed_at=None) -> AreaFact | None:
    """One typed area observation, or None when it carries no measurement."""
    if kind not in AREA_KINDS:
        raise ValueError(f"unknown area kind: {kind!r}")
    if scope not in SCOPES:
        raise ValueError(f"unknown area scope: {scope!r}")
    if minimum is None and maximum is None:
        return None
    return AreaFact(
        kind=kind,
        minimum=_number(minimum),
        maximum=_number(maximum),
        scope=scope,
        source=source,
        observed_at=observed_at,
    )


def _number(value):
    try:
        return float(value)
    except (TypeError, ValueError):
        return None


def area_issues(areas: list[AreaFact]) -> list[dict]:
    """Reasons an area range cannot be published as a single unit size."""
    issues: list[dict] = []
    by_kind = {}
    for fact in areas:
        if fact.minimum is None and fact.maximum is None:
            continue
        low = fact.minimum if fact.minimum is not None else fact.maximum
        high = fact.maximum if fact.maximum is not None else fact.minimum
        by_kind[fact.kind] = fact
        if low is not None and low < MIN_PLAUSIBLE_UNIT_AREA:
            issues.append({
                "code": "implausible_small_area",
                "field": f"{fact.kind}_area",
                "detail": f"starts at {low:g} m², below a plausible unit area",
            })
        if low and high and low > 0 and high / low > MAX_AREA_SPREAD:
            issues.append({
                "code": "area_spread_outlier",
                "field": f"{fact.kind}_area",
                "detail": f"{low:g}–{high:g} m² spans {high / low:.0f}x",
            })
    lot = by_kind.get("lot")
    built = by_kind.get("built") or by_kind.get("interior") or by_kind.get("unspecified")
    if lot and built and lot.maximum and built.minimum:
        if lot.maximum < built.minimum:
            issues.append({
                "code": "lot_smaller_than_built",
                "field": "lot_area",
                "detail": "the lot is smaller than the smallest built area",
            })
    return issues


def delivery_fact(dev: dict, *, as_of: str | None = None) -> dict:
    """Planned delivery, actual completion evidence and the difference.

    `normalize.parse_delivery` derives "ready" from a past date. That is a useful
    scheduling signal and not proof that the building was delivered, so the typed
    fact keeps the plan and the evidence apart.

    "Past" is measured against the payload's evidence date. Without one there is
    no date and no verdict: the build clock never decides that a planned delivery
    is late.
    """
    raw = str(dev.get("delivery") or "").strip() or None
    planned, state = normalize.parse_delivery(raw)
    today = as_of
    planned_in_past = bool(
        planned and today and planned[:10] <= str(today)[:10]
    )
    issues = []
    if planned_in_past:
        issues.append({
            "code": "planned_delivery_in_past_unconfirmed",
            "detail": f"planned for {planned[:10]} with no completion evidence",
        })
    return {
        "raw": raw,
        "planned": planned,
        "state": state,
        "planned_in_past": planned_in_past,
        "completion_evidence": False,
        "as_of": today,
        "issues": issues,
    }


# Fields whose observations describe a range across units and layouts. Two
# documents reporting 20 m² and 38 m² for a development are not disagreeing: one
# is the studio and the other a one-bedroom. Collapsing that variation into a
# single "conflict" made a reviewer "resolve" `maia` to one unit's size.
RANGE_FIELDS = {
    "size_m2_min", "size_m2_max", "size_m2_range",
    "lot_area_m2_min", "lot_area_m2_max", "lot_area_range",
    "bedrooms_min", "bedrooms_max", "bedrooms_range",
    "bathrooms", "bathrooms_range", "garage_spaces",
}

_RANGE_RE = re.compile(
    r"^\s*(\d+(?:[.,]\d+)?)\s*(?:-|–|—|to)\s*(\d+(?:[.,]\d+)?)\s*$",
    re.IGNORECASE,
)


def numeric_bounds(value) -> tuple[float, float] | None:
    """A finite number or a written range (`0-4`, `15.2 - 46.8`) as (low, high).

    Booleans, NaN/infinity and malformed ranges return None rather than a
    coerced bound, so they are never treated as a valid range.
    """
    number = _finite_number(value)
    if number is not None:
        return number, number
    match = _RANGE_RE.match(str(value or ""))
    if not match:
        return None
    low = _finite_number(match.group(1).replace(",", "."))
    high = _finite_number(match.group(2).replace(",", "."))
    if low is None or high is None:
        return None
    return (low, high) if low <= high else (high, low)


def narrows_range(field_name: str, current, proposed) -> bool:
    """Whether a reading would shrink a development range.

    A range narrowing is not automatically wrong (the current minimum can be a
    parking-space artefact), but it is the change that most often means a unit
    sheet is being applied to a development field. It goes to review instead of
    being written silently.
    """
    if field_name not in RANGE_FIELDS:
        return False
    current_bounds = numeric_bounds(current)
    proposed_bounds = numeric_bounds(proposed)
    if not current_bounds or not proposed_bounds:
        return False
    if field_name.endswith("_min"):
        return proposed_bounds[0] > current_bounds[0]
    if field_name.endswith("_max"):
        return proposed_bounds[1] < current_bounds[1]
    return False

# The bedroom word that makes a preceding number a typology, not a price or a
# unit count. Only the document's own `unit_types` content is parsed: a filename
# is never identity (that is how `maia`'s studio and one-bedroom became one unit).
_BEDROOM_WORD = (r"(?:bed|beds|bedroom|bedrooms|rec[aá]mara|rec[aá]maras|"
                 r"recamara|recamaras|dormitorio|dormitorios)")
_TYPOLOGY_SINGLETONS = (
    ("studio", re.compile(r"\b(?:studios?|estudios?|suites?|lofts?)\b", re.IGNORECASE)),
    ("penthouse", re.compile(r"\b(?:penthouses?|ph)\b", re.IGNORECASE)),
)
_TYPOLOGY_BED_RE = re.compile(
    r"([\d\s,&/.\-]+?)\s*(?:" + _BEDROOM_WORD + r")\b", re.IGNORECASE)


def typologies_named(unit_types) -> list[str]:
    """The typologies a document's own unit-type list names, sorted.

    `1 Bedroom` names one; `1 & 2 Bedrooms` and `Suites, Studios, 1 & 2
    Bedrooms, Penthouses` name several. Numbers without a bedroom word (a
    price, a unit total) are not typologies and are ignored.
    """
    text = str(unit_types or "")
    if not text:
        return []
    found: set[str] = set()
    for scope, pattern in _TYPOLOGY_SINGLETONS:
        if pattern.search(text):
            found.add(scope)
    for match in _TYPOLOGY_BED_RE.finditer(text):
        for token in re.findall(r"\d+", match.group(1)):
            try:
                number = int(token)
            except ValueError:
                continue
            if 1 <= number <= 9:
                found.add(f"{number}_bed")
    return sorted(found)


def _scope_from_unit_types(unit_types) -> str:
    """One named typology is that typology; several are `development`; none is
    `unknown`."""
    found = typologies_named(unit_types)
    if len(found) == 1:
        return found[0]
    if len(found) > 1:
        return "development"
    return SCOPE_UNKNOWN


def observation_scope(observation: dict) -> str:
    """The identity an observation's own source proves, or `unknown`.

    Only an explicitly stated `scope`/`subject` or the document's own
    `unit_types` list decides this. A filename or quote is never identity: that
    is what let a reviewer flatten a real development range (`maia`). An
    inventory or unit scope must be stated by the source, not inferred.
    """
    scope = str(observation.get("scope") or "").strip().casefold()
    if scope and scope != SCOPE_UNKNOWN:
        return scope
    return _scope_from_unit_types(observation.get("unit_types"))


# ---------------------------------------------------------------------------
# Typed comparison: two observations are only comparable when they describe
# the same subject, metric, basis and date. The catalogue's extracted fields
# are untyped, so the comparison has to be explicit here instead of "this field
# starts with size_m2_".
# ---------------------------------------------------------------------------

# ---------------------------------------------------------------------------
# Typed comparison: two observations are only comparable when they describe
# the same subject, metric, basis and date. The catalogue's extracted fields
# are untyped, so the comparison has to be explicit here instead of "this field
# starts with size_m2_".
# ---------------------------------------------------------------------------


def _distinct_values(values: list) -> list:
    distinct: list = []
    for value in values:
        if not any(values_equal(value, seen) for seen in distinct):
            distinct.append(value)
    return distinct


def _document_identity(observation: dict) -> tuple | None:
    """One document is one witness: revisions and translations are not independent.

    A localised revision (`... EN` / `... ES`) shares its locale-stripped name,
    so the name is preferred; `source_id` and the source content hash are
    fallbacks for observations with no usable filename. This is document
    *identity* for deduplication only: scope is read from the observation's own
    `scope`/`unit_types`, never guessed from the filename.
    """
    name = str(observation.get("source_document") or "").strip()
    if name:
        name = name.rsplit("/", 1)[-1]
        name = re.sub(r"\.[a-z0-9]{2,5}$", "", name, flags=re.IGNORECASE)
        tokens = [
            token for token in re.split(r"[^a-z0-9]+", name.casefold())
            if token and token not in _LOCALE_TOKENS
        ]
        if tokens:
            return ("name", " ".join(tokens))
    source_id = str(observation.get("source_id") or "").strip()
    if source_id:
        return ("id", source_id)
    content_hash = str(observation.get("document_hash") or "").strip()
    if content_hash:
        return ("hash", content_hash)
    return None


def _dedupe_revisions(observations: list[dict]) -> list[dict]:
    """Collapse repeated (translated) evidence of the same document and value."""
    unique = []
    seen = set()
    for observation in observations:
        identity = _document_identity(observation)
        key = (identity, str(observation.get("value"))) if identity else None
        if key is not None:
            if key in seen:
                continue
            seen.add(key)
        unique.append(observation)
    return unique


def _area_kind(field_name: str, observation: dict) -> str:
    kind = observation.get("kind") or observation.get("area_kind")
    if kind:
        return str(kind).strip().casefold()
    name = str(field_name or "")
    if name.startswith("lot_area"):
        return "lot"
    if name.startswith("size_m2") or name.startswith("area"):
        return "unspecified"
    return ""


def _observation_metric(field_name: str, observation: dict) -> str:
    """The metric a comparison groups by, without the kind.

    Explicitly different kinds are a conflict before grouping (`parking` vs
    `interior`); an unspecified kind is compatible with the field's own metric,
    so it is not allowed to hide a disagreement in a separate group.
    """
    return str(field_name or "")


def _observation_date(observation: dict) -> str | None:
    for key in ("issued_at", "date", "observed_at", "updated_at"):
        value = observation.get(key)
        if value:
            return _as_date(value) or str(value)[:10] or None
    return None


def _unit_identity(observation: dict) -> str:
    """The explicit comparison identity of an observation.

    `subject` is an identity the source or the AI *states* (`1-Bedroom-D`,
    `A101`); without one, the proven scope is the identity. `development` and
    `inventory` are aggregates, so their observations share one group and a
    disagreement there is a conflict, never a range. An unplaceable source
    stays `unknown`.
    """
    subject = str(observation.get("subject") or "").strip()
    if subject:
        return f"subject:{subject.casefold()}"
    return observation_scope(observation)


def _prepare_observations(observations: list) -> list[dict]:
    """Tag each observation with its proven scope and drop repeated revisions."""
    prepared = []
    for observation in observations or []:
        if not isinstance(observation, dict):
            continue
        prepared.append({
            **observation,
            "scope": observation.get("scope") or observation_scope(observation),
        })
    return _dedupe_revisions(prepared)


def _classify_conflict(field_name: str, observations: list[dict], values: list) -> str:
    """Equivalent, compatible range, real conflict, or unknown scope."""
    if not values:
        return "unresolved"
    # A single observation whose scope cannot be proved is not a development
    # fact: `unknown` means the classifier cannot place it, and one unplaceable
    # measurement must be withheld, not published as the resolved value (INV-2).
    # This is the same rule for one observation and for several, applied here so
    # `normalize_conflicts` and `resolve_facts` share it.
    if (field_name in RANGE_FIELDS and len(observations) == 1
            and _unit_identity(observations[0]) == SCOPE_UNKNOWN):
        return "scope_unknown"
    if len(values) <= 1:
        return "equivalent"
    if field_name not in RANGE_FIELDS:
        # A single-valued fact (currency, sale class) with two values disagrees.
        return "conflict"

    kinds = {
        kind for kind in (_area_kind(field_name, observation) for observation in observations)
        if kind and kind != "unspecified"
    }
    if len(kinds) > 1:
        # A parking space and an interior area in one field are not one range.
        return "conflict"

    identities = [_unit_identity(observation) for observation in observations]
    if SCOPE_UNKNOWN in identities:
        # The scope could not be proved, so it is neither a proven range across
        # unit types nor a same-unit contradiction. Leave it unresolved.
        return "scope_unknown"

    # Same subject + same metric + same date + same basis + unequal values is a
    # real conflict, even for a size or bedroom field. Development and inventory
    # observations share one group too: two development ranges that disagree are
    # a conflict (INV-2), never a range.
    by_group: dict[tuple, list] = {}
    for observation, identity in zip(observations, identities):
        key = (
            identity,
            _observation_metric(field_name, observation),
            _observation_date(observation),
            str(observation.get("currency") or "").upper() or None,
            str(observation.get("basis") or "") or None,
        )
        by_group.setdefault(key, []).append(observation.get("value"))
    for grouped in by_group.values():
        if len(_distinct_values(grouped)) > 1:
            return "conflict"

    # Distinct proven subjects/typologies: a compatible range.
    return "range"



def normalize_conflicts(conflicts: list | None) -> list[dict]:
    """Classify recorded differences by subject, metric, scope and date.

    - `68` and `68.0` are one value (`equivalent`).
    - Two sizes for *different* proven subjects/typologies are a compatible
      `range`.
    - Two sizes for the *same* subject, metric and date are a `conflict`; two
      development-scope measurements that disagree are a conflict too (INV-2),
      never a range.
    - An observation that cannot be scoped is `scope_unknown`; it is never
      assumed to be "development".
    - A single-valued fact (currency, sale class) with two values is a
      `conflict`.
    - Revisions and translations of one document are not independent witnesses.
    """
    result = []
    for item in conflicts or []:
        if not isinstance(item, dict):
            continue
        field_name = str(item.get("field") or "")
        observations = _prepare_observations(item.get("observations") or [])

        scopes: dict[str, list] = {}
        for observation in observations:
            bucket = scopes.setdefault(str(observation["scope"]), [])
            value = observation.get("value")
            if not any(values_equal(value, seen) for seen in bucket):
                bucket.append(value)

        values = _distinct_values([
            observation.get("value") for observation in observations
        ])

        entry = {
            "field": field_name,
            "values": values,
            "scopes": scopes,
            "observations": observations,
        }
        status = _classify_conflict(field_name, observations, values)
        entry["status"] = status
        if status == "range" and len(values) > 1:
            bounds = [numeric_bounds(value) for value in values]
            if all(bound is not None for bound in bounds):
                entry["min"] = min(bound[0] for bound in bounds)
                entry["max"] = max(bound[1] for bound in bounds)
        result.append(entry)
    return result


# ---------------------------------------------------------------------------
# One typed price: facts.resolve_price is the single precedence rule for the
# amount a listing publishes. The subject decides which observations are even
# admissible; the source decides which admissible one is quoted.
# ---------------------------------------------------------------------------

def _price_scope_reason(observation: dict, subject_kind: str) -> str | None:
    """Why an observation's scope cannot describe the subject, or None.

    An observation with no stated scope is `scope_unknown` (the source did not
    say what it prices); a stated scope that describes something else is
    `subject_scope_mismatch`. Both are refusals, never a silent preference.
    """
    scope = str(observation.get("scope") or "").strip().casefold()
    compatible = _PRICE_SCOPES_FOR_SUBJECT.get(subject_kind,
                                               _PRICE_SCOPES_FOR_SUBJECT["development"])
    if not scope or scope == SCOPE_UNKNOWN:
        return "scope_unknown"
    # Some standalone resales are stored on legacy development rows. The
    # exact, version-backed brochure ask still describes one home.
    if (subject_kind == "development" and scope == "unit"
            and observation.get("source_kind") == "brochure"
            and observation.get("shape") == "exact"
            and observation.get("source_quote") and observation.get("document_hash")):
        return None
    if scope not in compatible:
        return "subject_scope_mismatch"
    return None


def _price_observation_summary(observation: dict) -> dict:
    return {
        key: observation.get(key)
        for key in ("source_kind", "source_document", "source_id", "scope",
                    "raw", "observed_at", "currency", "currency_source", "status")
        if observation.get(key) not in (None, "")
    }


def _price_observation_rank(observation: dict) -> tuple:
    """Precedence among compatible observations: the documented source order.

    Lower is better, and the order is the one the catalogue already quoted from
    (preferred price sheet, then availability map, then brochure, then the
    operator row). The subject decides admissibility; this only orders what is
    left, so it cannot reintroduce an incompatible amount.
    """
    kind = str(observation.get("source_kind") or "").strip()
    return (_PRICE_SOURCE_ORDER.get(kind, len(_PRICE_SOURCE_ORDER)),
            str(observation.get("observed_at") or ""))


def _on_request_price(subject_kind: str, *, shape: str, reason: str | None,
                      evidence: list | None = None,
                      observed_at: str | None = None) -> dict:
    return {
        "raw": None,
        "amount_min": None,
        "amount_max": None,
        "currency": None,
        "currency_explicit": False,
        "currency_source": "none",
        "basis": "unknown",
        "scope": None,
        "status": "on_request",
        "shape": shape,
        "subject_kind": subject_kind,
        "source_kind": None,
        "subject": None,
        "source": None,
        "issued_at": None,
        "observed_at": observed_at,
        "evidence": list(evidence or []),
        "reason": reason,
    }


def resolve_price(observations, *, subject_kind: str = "development") -> dict:
    """The one price a listing's subject may publish, from typed observations.

    Pure: it compares what the caller already built, and never re-reads a
    display string. An observation whose `scope` cannot describe `subject_kind`
    is rejected with a named reason (`subject_scope_mismatch`, or
    `scope_unknown` when the source stated no scope). A `unit` subject therefore
    can never resolve a project price: it resolves `on_request` with a reason
    that says the source publishes the project price, not a price for this unit.
    """
    subject_kind = (subject_kind or "development").strip().casefold()
    if subject_kind not in SUBJECT_KINDS:
        subject_kind = "development"
    observations = [item for item in (observations or []) if isinstance(item, dict)]

    accepted: list[dict] = []
    rejected: list[dict] = []
    for observation in observations:
        reason = _price_scope_reason(observation, subject_kind)
        if reason:
            rejected.append({**_price_observation_summary(observation),
                             "reason": reason})
            continue
        accepted.append(observation)

    result = {
        "price": None,
        "rejected": rejected,
        "reason": None,
        "observations": [_price_observation_summary(item) for item in observations],
    }
    if accepted:
        winner = min(accepted, key=_price_observation_rank)
        low = _finite_number(winner.get("amount_min", winner.get("min")))
        high = _finite_number(winner.get("amount_max", winner.get("max")))
        if low is None and high is None:
            # A stated but unreadable amount is not a price, and it is not
            # silence either: the text stays on the fact so the publication gate
            # and the reviewer can see that the source stated something a person
            # has to read. It renders no amount.
            price = dict(winner)
            price.update({
                "amount_min": None, "amount_max": None,
                "shape": "unknown", "subject_kind": subject_kind,
                "observed_at": _as_date(winner.get("observed_at")),
                "evidence": [_price_observation_summary(item) for item in accepted],
                "reason": None,
            })
            price.setdefault("raw", None)
            result["price"] = price
            return result
        else:
            if low is None:
                low = high
            if high is None:
                high = low
            price = dict(winner)
            price.update({
                "amount_min": low,
                "amount_max": high,
                "shape": winner.get("shape") or "exact",
                "subject_kind": subject_kind,
                "observed_at": _as_date(winner.get("observed_at")),
                "evidence": [_price_observation_summary(item) for item in accepted],
                "reason": None,
            })
            price.setdefault("raw", None)
            result["price"] = price
            return result

    # Nothing admissible. Say why, and never fall back to an incompatible amount.
    evidence = rejected or [_price_observation_summary(item) for item in observations]
    dates = sorted(str(item.get("observed_at") or "")[:10]
                   for item in evidence if item.get("observed_at"))
    observed_at = dates[-1] if dates else None
    mismatched = [item for item in rejected
                  if item.get("reason") == "subject_scope_mismatch"]
    if mismatched and subject_kind == "unit":
        shape = "on_request"
        reason = ("the source publishes the project price and no price for this unit")
    elif mismatched:
        shape = "on_request"
        reason = ("the source states a price for one unit, not for this development")
    elif rejected:
        shape = "on_request"
        reason = "the source does not say what its price describes"
    elif observations:
        shape = "on_request"
        reason = "the price observation carries no amount"
    else:
        shape = "unknown"
        reason = "no price observation"
    result["price"] = _on_request_price(
        subject_kind, shape=shape, reason=reason, evidence=evidence,
        observed_at=observed_at,
    )
    result["reason"] = reason
    return result


def _amount_text(amount: float, currency: str | None) -> str:
    """One amount in its own currency, in the form the page shows it."""
    code = str(currency or "").strip().upper()
    if code == "USD":
        return f"${amount:,.0f} USD"
    number = f"{amount:,.0f}"
    return f"{number} {code}" if code else number


def _amount_span(low: float, high: float, currency: str | None) -> str:
    code = str(currency or "").strip().upper()
    if code == "USD":
        return f"${low:,.0f} - ${high:,.0f} USD"
    first = f"{low:,.0f}"
    second = f"{high:,.0f}"
    body = f"{first} - {second}"
    return f"{body} {code}" if code else body


def price_note(price, low, high, currency: str | None, *,
               locale: str = "en") -> str | None:
    """The qualifier text for a delivered amount, in each published language.

    Callers pass the amounts they actually deliver (converted for a development,
    as stated for a unit), so the note and the numeric fields cannot disagree
    about currency. `from` is the only shape whose wording changes by locale.
    """
    price = price if isinstance(price, dict) else (price or {})
    shape = str(price.get("shape") or "unknown")
    if low is None:
        return None
    low = float(low)
    high = float(high) if high is not None else low
    if shape == "range" and not values_equal(low, high):
        return _amount_span(low, high, currency)
    text = _amount_text(low, currency)
    if shape == "from":
        return f"Desde {text}" if str(locale).lower().startswith("es") else f"From {text}"
    return text


def price_display(price) -> str | None:
    """The display string a typed price renders to, or None when it has none.

    `structured.price_range` is this value: the fact's own text, so the string
    can never outlive the fact's scope or currency decision. A fact withdrawn by
    subject scope (`on_request`) renders nothing; a stated but unreadable amount
    keeps its text so the publication gate can reject it instead of mistaking it
    for silence.
    """
    price = price if isinstance(price, dict) else (price or {})
    raw = str(price.get("raw") or "").strip()
    shape = str(price.get("shape") or "unknown")
    if shape == "on_request":
        # Withdrawn by subject scope: the amount and the string go together.
        return None
    if price.get("amount_min") is None and price.get("amount_max") is None:
        # A stated but unreadable amount keeps its text: the gate must reject it
        # rather than mistake it for a price nobody stated.
        return raw or None
    if raw:
        return raw
    low = price.get("amount_min")
    high = price.get("amount_max")
    return _amount_span(float(low), float(high if high is not None else low),
                        price.get("currency"))


def structured_price(structured: dict | None, *, subject_kind: str | None = None,
                     as_of: str | None = None) -> dict:
    """The typed price of a payload, from `structured.price` alone.

    A payload stored before S11 has no typed fact; for those the one builder
    reads the legacy display string once, so an adapter never re-parses it.
    New code reads `structured["price"]` and nothing else.

    `as_of` is the payload's own evidence date. A re-typed legacy amount is
    dated by it (or by `structured["as_of"]`), never by the build clock: the
    same payload must type the same fact on every build.
    """
    structured = structured or {}
    price = structured.get("price")
    display = str(structured.get("price_range") or "").strip()
    if isinstance(price, dict) and price.get("shape"):
        typed = str(price.get("raw") or "").strip()
        withdrawn = str(price.get("shape")) in {"on_request", "unknown"}
        if display and not withdrawn and display != typed:
            # The payload's display string no longer matches its typed fact, so
            # it was edited after composition. One fact, one answer: the string
            # a consumer would render is the amount this payload states, and a
            # review identity has to notice it.
            price = None
        else:
            if subject_kind and not price.get("subject_kind"):
                price = {**price, "subject_kind": subject_kind}
            return price
    raw = display
    if not raw:
        return _on_request_price(
            subject_kind or "development", shape="unknown",
            reason="no price observation",
        )
    fact = build_price_fact(
        raw,
        currency=structured.get("currency"),
        currency_evidence=structured.get("currency_source"),
        listing_type=structured.get("listing_type"),
        subject_kind=subject_kind,
        source_kind="legacy_payload",
        observed_at=as_of or structured.get("as_of"),
    ).as_dict()
    fact["reason"] = None
    return fact


# ---------------------------------------------------------------------------
# One resolver: facts.resolve_facts is the single precedence rule. Everything
# else (structured fields, top-level size_m2_*, typed facts, copy) is a
# projection of its output.
# ---------------------------------------------------------------------------

# Fields the resolver settles: `RESOLVED_FIELDS` above, in that order. They stay
# equal to the readable fields so the catalogue and the reading write-path agree
# on what "one value" means.

# Fields that must be resolved as a pair: either both are resolved or both are
# withheld, so no half-applied range is ever emitted.
BOUND_PAIRS = (
    ("size_m2_min", "size_m2_max"),
    ("lot_area_m2_min", "lot_area_m2_max"),
    ("bedrooms_min", "bedrooms_max"),
)


def _field_number(value) -> float | None:
    """A resolved field value: a finite, non-negative number or None."""
    number = _finite_number(value)
    if number is None or number < 0:
        return None
    return number


def _field_resolved_value(field_name: str, values: list) -> float | None:
    """The one value a field's compatible observations resolve to.

    A `_max` field takes the highest bound, everything else the lowest. Each
    value may itself be a number or a written range; a value with no numeric
    bound makes the whole field unresolved.
    """
    bounds = [numeric_bounds(value) for value in values]
    if not bounds or any(bound is None for bound in bounds):
        return None
    if str(field_name).endswith("_max"):
        return max(bound[1] for bound in bounds)
    return min(bound[0] for bound in bounds)


def _observations_by_field(structured: dict) -> dict[str, list[dict]]:
    """The typed observations, grouped by field.

    `fact_observations` is the explicit list; `fact_evidence` is the same
    evidence the payload publishes, so it is the fallback for callers that only
    carry that key. A composed numeric field with no observation is treated as
    its own extracted observation, so overlaying a reading on a composed payload
    does not drop the extracted value.
    """
    observations: list[dict] = []
    for key in ("fact_observations", "fact_evidence"):
        value = structured.get(key)
        if isinstance(value, list):
            observations = [item for item in value if isinstance(item, dict)]
            break
    else:
        for item in structured.get("fact_conflicts") or []:
            if not isinstance(item, dict):
                continue
            field = item.get("field")
            for observation in item.get("observations") or []:
                if isinstance(observation, dict):
                    observations.append({**observation, "field": field})

    by_field: dict[str, list[dict]] = {}
    for observation in observations:
        field = str(observation.get("field") or "")
        if field:
            by_field.setdefault(field, []).append(observation)

    for field in RESOLVED_FIELDS:
        if field in by_field:
            continue
        composed = structured.get(field)
        if isinstance(composed, (int, float)) and not isinstance(composed, bool):
            if _finite_number(composed) is not None:
                by_field[field] = [{
                    "field": field, "value": composed, "scope": "development",
                    "source_kind": "extracted",
                }]
    return by_field


def _readings_by_field(current_readings) -> dict[str, dict]:
    """Active readings the caller has already filtered for freshness.

    Only development-scope readings apply to the resolved development fields; a
    typology-scope reading is kept for the consumer but does not replace the
    development value.
    """
    readings: dict[str, dict] = {}
    if isinstance(current_readings, dict):
        candidates = list(current_readings.values())
    elif isinstance(current_readings, (list, tuple)):
        candidates = list(current_readings)
    else:
        return readings
    for reading in candidates:
        if not isinstance(reading, dict):
            continue
        field = str(reading.get("field_name") or "")
        if not field or field in readings:
            continue
        scope = str(reading.get("scope") or "").strip()
        if scope and scope != "development":
            continue
        readings[field] = reading
    return readings


def resolve_facts(structured: dict | None, *, current_readings=None,
                  overrides: dict | None = None,
                  subject_kind: str | None = None) -> dict:
    """One canonical resolved view of a development's readable facts.

    Pure: no DB, no clock, no model. Precedence per field is operator override,
    then a supplied *current* reading (the caller filters freshness), then the
    classified observations: `equivalent` is their single value, `range` is the
    typed min/max across compatible subjects, and `conflict`/`scope_unknown`/
    nothing is `None`. Paired bounds resolve together; an inverted range
    resolves both to `None` with `inverted_range`, never a half-applied pair.

    The typed price is resolved by the same call (`price`, `price_rejected`,
    `price_reason`): one amount, for one subject, chosen once.
    """
    structured = structured or {}
    overrides = overrides if isinstance(overrides, dict) else {}
    by_field = _observations_by_field(structured)
    readings = _readings_by_field(current_readings)

    values: dict[str, float | None] = {}
    provenance: dict[str, dict] = {}
    unresolved: list[dict] = []
    suppressed: list[dict] = []

    fields = list(RESOLVED_FIELDS)
    for field in by_field:
        if field in RESOLVED_FIELDS and field not in fields:
            fields.append(field)

    for field in fields:
        observations = by_field.get(field) or []
        override = overrides.get(field)
        if isinstance(override, dict) and override.get("value") is not None:
            override_value = _field_number(override.get("value"))
            if override_value is not None:
                values[field] = override_value
                provenance[field] = {
                    "kind": "operator", "source": override.get("source_label"),
                    "input_hash": None, "status": "operator",
                }
                if field in readings:
                    suppressed.append({"field": field, "reason": "operator_override"})
                continue
        reading = readings.get(field)
        if reading is not None:
            action = str(reading.get("action") or "value").strip()
            if action == "withhold":
                # A reviewed withholding is an explicit "no value" for this
                # field: it masks both active readings and extracted
                # observations, while an operator override above still wins
                # and the reading history stays intact.
                locator = reading.get("locator")
                locator = locator if isinstance(locator, dict) else {}
                reason = (str(locator.get("reason_code") or "").strip()
                          or "reviewed_withholding")
                values[field] = None
                provenance[field] = {
                    "kind": "withheld", "source": reading.get("source_label"),
                    "input_hash": reading.get("input_hash") or reading.get("source_hash"),
                    "status": "withheld", "reason": reason,
                }
                unresolved.append({
                    "field": field, "status": "withheld", "reason": reason,
                    "observations": [],
                })
                continue
            reading_value = _field_number(reading.get("value"))
            if reading_value is not None:
                values[field] = reading_value
                provenance[field] = {
                    "kind": "reading", "source": reading.get("source_label"),
                    "input_hash": reading.get("input_hash") or reading.get("source_hash"),
                    "status": "reading",
                }
                continue
        prepared = _prepare_observations(observations)
        distinct = _distinct_values([o.get("value") for o in prepared])
        status = _classify_conflict(field, prepared, distinct)
        resolved = None
        if status in {"equivalent", "range"}:
            resolved = _field_resolved_value(field, distinct)
        if status in {"equivalent", "range"} and resolved is not None:
            values[field] = resolved
            provenance[field] = {
                "kind": "range" if status == "range" else "extracted",
                "source": next((str(o.get("source_document"))
                                for o in prepared if o.get("source_document")), None),
                "input_hash": None, "status": status,
            }
        else:
            values[field] = None
            unresolved.append({
                "field": field,
                "status": status,
                "reason": "no_observation" if not prepared else status,
                "observations": prepared,
            })

    for low_field, high_field in BOUND_PAIRS:
        low = values.get(low_field)
        high = values.get(high_field)
        if low is None and high is None:
            continue
        if low is None or high is None:
            values[low_field] = None
            values[high_field] = None
            provenance.pop(low_field, None)
            provenance.pop(high_field, None)
            for field in (low_field, high_field):
                unresolved.append({
                    "field": field, "status": "unresolved",
                    "reason": "pair_incomplete",
                    "observations": by_field.get(field) or [],
                })
            continue
        if float(low) > float(high):
            values[low_field] = None
            values[high_field] = None
            provenance.pop(low_field, None)
            provenance.pop(high_field, None)
            for field in (low_field, high_field):
                unresolved.append({
                    "field": field, "status": "unresolved",
                    "reason": "inverted_range",
                    "observations": by_field.get(field) or [],
                })

    price = _resolved_structured_price(structured, subject_kind=subject_kind)
    return {
        "values": values,
        "provenance": provenance,
        "unresolved": unresolved,
        "suppressed": suppressed,
        "price": price.get("price"),
        "price_rejected": price.get("rejected") or [],
        "price_reason": price.get("reason"),
    }


def _resolved_structured_price(structured: dict, *,
                               subject_kind: str | None = None) -> dict:
    """Resolve the payload's typed price, or pass an already-resolved one on."""
    kind = (subject_kind or structured.get("subject_kind") or "development")
    kind = str(kind).strip().casefold()
    observations = structured.get("price_observations")
    if isinstance(observations, list):
        return resolve_price(observations, subject_kind=kind)
    price = structured.get("price")
    if isinstance(price, dict) and price.get("shape"):
        return {"price": price, "rejected": structured.get("price_rejected") or [],
                "reason": structured.get("price_reason")}
    return {"price": None, "rejected": [], "reason": None}


def validate_resolved_set(values: dict | None) -> list[str]:
    """Whether a resolved value set is internally publishable.

    Returns the list of errors; empty means valid. It enforces the pair and
    bound rules `resolve_facts` applies, so the commit path can validate a whole
    proposed set once instead of checking each row against its old companion.
    """
    values = values if isinstance(values, dict) else {}
    errors: list[str] = []
    for field, value in values.items():
        if value is None:
            continue
        number = _finite_number(value)
        if number is None:
            errors.append(f"{field}: value is not a finite number")
        elif number < 0:
            errors.append(f"{field}: value cannot be negative")
    for low_field, high_field in BOUND_PAIRS:
        low = values.get(low_field)
        high = values.get(high_field)
        if low is None and high is None:
            continue
        if low is None or high is None:
            errors.append(
                f"{low_field}/{high_field}: both bounds must be resolved together"
            )
            continue
        low_number = _finite_number(low)
        high_number = _finite_number(high)
        if low_number is not None and high_number is not None and low_number > high_number:
            errors.append(
                f"{low_field}/{high_field}: inverted range {low_number:g}>{high_number:g}"
            )
    return errors


def typed_facts(structured: dict | None, dev: dict | None = None, *,
                as_of: str | None = None, source: str | None = None) -> dict:
    """Assemble the typed view of one development's published facts.

    `as_of` is the evidence date of the payload (the newest source modification,
    or an explicit date from a scheduled event). Nothing here is stamped with the
    build clock: without an evidence date a fact carries no date at all, so the
    same payload types the same facts on every build.
    """
    structured = structured or {}
    dev = dev or {}
    observed = as_of or structured.get("as_of") or None

    # The typed price is read, never re-derived from a second parse: a payload
    # composed after S11 carries `structured.price`, and a legacy payload is
    # typed once here by the one builder, dated by the payload's evidence.
    if not structured.get("price") and dev.get("price_range") \
            and "price_range" not in structured and structured.get("price_source") != "none":
        structured = {**structured, "price_range": dev.get("price_range")}
    price = structured_price(structured, as_of=observed)
    price = {**price, "observed_at": price.get("observed_at") or observed}

    areas = []
    size = build_area_fact(
        "unspecified", structured.get("size_m2_min"), structured.get("size_m2_max"),
        source=source, observed_at=observed,
    )
    if size:
        areas.append(size)
    lot = build_area_fact(
        "lot", structured.get("lot_area_m2_min"), structured.get("lot_area_m2_max"),
        source=source, observed_at=observed,
    )
    if lot:
        areas.append(lot)

    raw_type = structured.get("property_type") or dev.get("property_type")
    canonical_type = normalize.canonical_property_type(raw_type)
    withheld_groups = active_withholding_groups(
        dev.get("slug") or structured.get("dev_slug")
    )
    delivery_withheld = (
        "delivery" in withheld_groups
        and not withholding_overridden(structured, "delivery")
    )

    result = {
        "version": FACTS_VERSION,
        "as_of": observed,
        "price": price,
        "price_status": price.get("status"),
        "areas": [fact.as_dict() for fact in areas],
        "area_issues": area_issues(areas),
        "delivery": delivery_fact(dev, as_of=observed),
        "conflicts": normalize_conflicts(structured.get("fact_conflicts")),
        "property_type": {"raw": raw_type, "canonical": canonical_type},
    }
    if delivery_withheld:
        result["delivery"] = None
    return result
