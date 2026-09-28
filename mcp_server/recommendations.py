# -*- coding: utf-8 -*-
"""Deterministic recommendation ranking for catalog developments.

The public entry point is :func:`recommend`.  It accepts rows returned by
``catalog.search_by_criteria`` as well as a full catalog payload containing
``development`` and ``structured`` dictionaries.  Preference fields are soft
by default.  A caller that wants filtering must name those fields in
``hard_constraints``; a hard constraint with unknown data is not a match.

This module deliberately only uses facts present in the catalog.  In
particular, it does not estimate rental income, HOA fees, appreciation, or
investment returns.
"""
from __future__ import annotations

import math
import re
from collections.abc import Iterable, Mapping
from numbers import Real
from typing import Any

from . import currency, normalize


DEFAULT_LIMIT = 10
_SUPPORTED_CURRENCIES = frozenset(currency.SUPPORTED)
_FIELDS = (
    "location",
    "price",
    "bedrooms",
    "property_type",
    "delivery_status",
    "amenities",
    "purpose",
)
_WEIGHTS = {
    "location": 25,
    "price": 25,
    "bedrooms": 15,
    "property_type": 10,
    "delivery_status": 10,
    "amenities": 10,
    "purpose": 5,
}
_HARD_FIELD_ALIASES = {
    "location": "location",
    "locations": "location",
    "price": "price",
    "min_price": "price",
    "max_price": "price",
    "budget": "price",
    "bedrooms": "bedrooms",
    "property_type": "property_type",
    "delivery_status": "delivery_status",
    "amenities": "amenities",
    "purpose": "purpose",
}


def recommend(
    developments: Iterable[Mapping[str, Any]],
    profile: Mapping[str, Any] | None = None,
    *,
    locations: str | Iterable[str] | None = None,
    min_price: int | float | str | None = None,
    max_price: int | float | str | None = None,
    currency: str | None = None,
    bedrooms: int | None = None,
    property_type: str | Iterable[str] | None = None,
    delivery_status: str | Iterable[str] | None = None,
    amenities: str | Iterable[str] | None = None,
    purpose: str | Iterable[str] | None = None,
    hard_constraints: Iterable[str] | Mapping[str, Any] | bool | None = None,
    limit: int | None = None,
) -> list[dict[str, Any]]:
    """Return ranked, explainable recommendations.

    ``profile`` may contain any of the keyword fields.  Keyword arguments take
    precedence when supplied.  ``location`` is accepted as a singular profile
    alias; the public keyword is ``locations``.  Preference fields are scored
    but do not filter unless listed in ``hard_constraints`` (or ``required``
    in a profile).  Use ``"price"`` for either price bound.

    Each returned dictionary contains the original catalog fields plus:

    ``match_score``
        A 0-100 preference-fit score.  Unknown facts contribute no match.
    ``reasons`` / ``tradeoffs``
        Positive evidence and known mismatches or limitations, respectively.
    ``missing_data``
        Canonical fields that could not be evaluated from the candidate.
    ``data_confidence``
        A separate 0-1 measure of catalog evidence quality/completeness.

    A full payload can be passed as a candidate; its ``development`` and
    ``structured`` dictionaries are flattened for evaluation without changing
    the input.  Results are sorted by score, confidence, name, then slug, so
    input order never affects ties.
    """
    criteria = _build_criteria(
        profile,
        locations=locations,
        min_price=min_price,
        max_price=max_price,
        currency=currency,
        bedrooms=bedrooms,
        property_type=property_type,
        delivery_status=delivery_status,
        amenities=amenities,
        purpose=purpose,
        hard_constraints=hard_constraints,
        limit=limit,
    )

    if isinstance(developments, Mapping):
        candidates: Iterable[Mapping[str, Any]] = [developments]
    else:
        candidates = developments or []

    ranked: list[dict[str, Any]] = []
    for candidate in candidates:
        if not isinstance(candidate, Mapping):
            raise TypeError("developments must contain mapping objects")
        item = _flatten_candidate(candidate)
        evaluation = _evaluate(item, criteria)
        if evaluation["hard_failures"]:
            continue
        result = dict(candidate)
        # Flat catalog fields are useful to the future server integration even
        # when the source was a full build_payload response.
        for key, value in item.items():
            result.setdefault(key, value)
        result.update({
            "match_score": evaluation["match_score"],
            "reasons": evaluation["reasons"],
            "tradeoffs": evaluation["tradeoffs"],
            "missing_data": evaluation["missing_data"],
            "data_confidence": evaluation["data_confidence"],
        })
        ranked.append(result)

    ranked.sort(key=lambda row: (
        -row["match_score"],
        -row["data_confidence"],
        _text(row.get("name")),
        _text(row.get("slug")),
    ))
    return ranked[:criteria["limit"]]


def rank_recommendations(
    developments: Iterable[Mapping[str, Any]],
    profile: Mapping[str, Any] | None = None,
    **kwargs: Any,
) -> list[dict[str, Any]]:
    """Alias for :func:`recommend` for server integrations that prefer a verb."""
    return recommend(developments, profile, **kwargs)


def _build_criteria(profile: Mapping[str, Any] | None, **overrides: Any) -> dict[str, Any]:
    if profile is None:
        raw: dict[str, Any] = {}
    elif isinstance(profile, Mapping):
        raw = dict(profile)
        nested = raw.get("preferences") or raw.get("criteria")
        if isinstance(nested, Mapping):
            merged = dict(nested)
            merged.update(raw)
            raw = merged
    else:
        raise TypeError("profile must be a mapping or None")

    # Profile aliases make the API convenient for a user profile without
    # forcing the server layer to rewrite it first.
    aliases = {
        "location": "locations",
        "preferred_locations": "locations",
        "budget_min": "min_price",
        "budget_max": "max_price",
        "property_types": "property_type",
        "delivery": "delivery_status",
        "required_amenities": "amenities",
    }
    for old, new in aliases.items():
        if new not in raw and old in raw:
            raw[new] = raw[old]

    for key, value in overrides.items():
        if value is not None:
            raw[key] = value

    raw_min = raw.get("min_price")
    raw_max = raw.get("max_price")
    if raw_min is None and raw_max is None and raw.get("price_range") is not None:
        parsed = normalize.parse_price_range(raw.get("price_range"))
        raw_min, raw_max = parsed["min"], parsed["max"]
        if raw.get("currency") is None and parsed["currency_explicit"]:
            raw["currency"] = parsed["currency"]
    if raw.get("currency") is None:
        # A bound may carry its own explicit currency, e.g. ``"500,000 MXN"``.
        # Let the shared parser decide whether that token is unambiguous.
        bound_currencies = {
            parsed["currency"]
            for value in (raw_min, raw_max)
            if isinstance(value, str)
            for parsed in [normalize.parse_price_range(value)]
            if parsed["has_price"] and parsed["currency_explicit"]
        }
        if len(bound_currencies) == 1:
            raw["currency"] = bound_currencies.pop()

    min_value = _price_bound(raw_min, "min_price")
    max_value = _price_bound(raw_max, "max_price")
    if min_value is not None and max_value is not None and min_value > max_value:
        raise ValueError("min_price cannot exceed max_price")

    target_currency = _currency_code(raw.get("currency") or "USD")
    try:
        requested_bedrooms = _integer(raw.get("bedrooms"), "bedrooms")
    except ValueError:
        raise
    if requested_bedrooms is not None and requested_bedrooms < 0:
        raise ValueError("bedrooms cannot be negative")

    requested_amenities, unknown_amenity = _amenity_preferences(raw.get("amenities"))
    criteria_fields = set()
    locations_value = _values(raw.get("locations"))
    property_values = _values(raw.get("property_type"))
    delivery_values = _values(raw.get("delivery_status"))
    purpose_values = _values(raw.get("purpose"))
    if locations_value:
        criteria_fields.add("location")
    if min_value is not None or max_value is not None:
        criteria_fields.add("price")
    if requested_bedrooms is not None:
        criteria_fields.add("bedrooms")
    if property_values:
        criteria_fields.add("property_type")
    if delivery_values:
        criteria_fields.add("delivery_status")
    if requested_amenities or unknown_amenity:
        criteria_fields.add("amenities")
    if purpose_values:
        criteria_fields.add("purpose")

    hard_source = raw.get("hard_constraints", raw.get("required", []))
    if overrides.get("hard_constraints") is not None:
        hard_source = overrides["hard_constraints"]
    hard_fields = _hard_fields(hard_source, criteria_fields)
    if raw.get("strict") is True:
        hard_fields = set(criteria_fields)

    return {
        "locations": locations_value,
        "min_price": min_value,
        "max_price": max_value,
        "currency": target_currency,
        "bedrooms": requested_bedrooms,
        "property_type": property_values,
        "delivery_status": delivery_values,
        "amenities": requested_amenities,
        "unknown_amenity": unknown_amenity,
        "purpose": purpose_values,
        "fields": criteria_fields,
        "hard_fields": hard_fields,
        "limit": _limit(raw.get("limit") if overrides.get("limit") is None else overrides["limit"]),
    }


def _evaluate(item: Mapping[str, Any], criteria: Mapping[str, Any]) -> dict[str, Any]:
    statuses: dict[str, bool | None] = {}
    reasons: list[str] = []
    tradeoffs: list[str] = []
    missing: list[str] = []

    for field in _FIELDS:
        if field not in criteria["fields"]:
            continue
        status, reason, tradeoff, is_missing = _evaluate_field(item, field, criteria)
        statuses[field] = status
        if reason:
            reasons.append(reason)
        if tradeoff:
            tradeoffs.append(tradeoff)
        if is_missing:
            missing.append(field)

    hard_failures = [
        field for field in criteria["hard_fields"]
        if statuses.get(field) is not True
    ]
    total_weight = sum(_WEIGHTS[field] for field in criteria["fields"])
    score = 0.0
    if total_weight:
        score = sum(
            _WEIGHTS[field] * _field_score(item, field, criteria)
            for field, status in statuses.items() if status is True
        ) / total_weight * 100
    # Avoid exposing binary floating point noise in an API response.
    score = round(score, 2)

    if not criteria["fields"]:
        tradeoffs.append("No preference criteria were supplied; this is a neutral ranking.")
    if criteria["unknown_amenity"] and "amenities" in criteria["fields"]:
        if "amenities" not in missing:
            missing.append("amenities")
        tradeoffs.append("At least one requested amenity is outside the catalog vocabulary and is unverified.")

    confidence = _data_confidence(item)
    return {
        "match_score": score,
        "reasons": reasons,
        "tradeoffs": tradeoffs,
        "missing_data": missing,
        "data_confidence": confidence,
        "hard_failures": hard_failures,
    }


def _field_score(item: Mapping[str, Any], field: str,
                 criteria: Mapping[str, Any]) -> float:
    """Return a graded score for a matched field where partial fit matters."""
    if field != "price":
        return 1.0
    price = _item_price(item)
    if price is None:
        return 0.0
    low, high, source_currency = price
    low = currency.convert(low, source_currency, criteria["currency"])
    high = currency.convert(high, source_currency, criteria["currency"])
    if low is None or high is None:
        return 0.0
    minimum, maximum = criteria["min_price"], criteria["max_price"]
    fully_within = (
        (minimum is None or low >= minimum)
        and (maximum is None or high <= maximum)
    )
    return 1.0 if fully_within else 0.5


def _evaluate_field(
    item: Mapping[str, Any], field: str, criteria: Mapping[str, Any]
) -> tuple[bool | None, str | None, str | None, bool]:
    if field == "location":
        actual = _location_text(item)
        if not actual:
            return None, None, "Location is not documented, so location fit is unverified.", True
        wanted = criteria["locations"]
        if any(_contains(actual, value) or _contains(value, actual) for value in wanted):
            return True, f"Location matches {', '.join(wanted)}.", None, False
        return False, None, f"Location is {actual}, outside the requested areas.", False

    if field == "price":
        price = _item_price(item)
        if price is None:
            return None, None, "Price or price currency is not documented, so budget fit is unverified.", True
        low, high, source_currency = price
        target = criteria["currency"]
        low_converted = currency.convert(low, source_currency, target)
        high_converted = currency.convert(high, source_currency, target)
        if low_converted is None or high_converted is None:
            return None, None, "Price currency could not be converted, so budget fit is unverified.", True
        minimum, maximum = criteria["min_price"], criteria["max_price"]
        if maximum is not None and low_converted > maximum:
            return False, None, "The starting price is above the requested maximum budget.", False
        if minimum is not None and high_converted < minimum:
            return False, None, "The price range is below the requested minimum budget.", False
        lower_ok = minimum is None or low_converted >= minimum
        upper_ok = maximum is None or high_converted <= maximum
        if lower_ok and upper_ok:
            return True, "The documented price range is within budget.", None, False
        return (
            True,
            "The documented price range overlaps the requested budget.",
            "Only part of the documented price range fits the requested budget.",
            False,
        )

    if field == "bedrooms":
        available = _bedroom_values(item)
        if available is None:
            return None, None, "Bedroom configurations are not documented.", True
        requested = criteria["bedrooms"]
        if requested in available:
            return True, f"Offers a documented {requested}-bedroom configuration.", None, False
        return False, None, f"The documented bedroom configurations do not include {requested} bedrooms.", False

    if field == "property_type":
        actual = _text(item.get("property_type"))
        if not actual:
            return None, None, "Property type is not documented.", True
        if any(_contains(actual, wanted) for wanted in criteria["property_type"]):
            return True, f"Property type matches {actual}.", None, False
        return False, None, f"Property type is {actual}, not one of the requested types.", False

    if field == "delivery_status":
        actual = _text(item.get("delivery_status"))
        if not actual:
            return None, None, "Delivery status is not documented.", True
        if any(_contains(actual, wanted) for wanted in criteria["delivery_status"]):
            return True, f"Delivery status is documented as {actual}.", None, False
        return False, None, f"Delivery status is {actual}, not one of the requested statuses.", False

    if field == "amenities":
        if "amenities" not in item or item.get("amenities") is None:
            return None, None, "Amenities are not documented.", True
        actual = set(normalize.normalize_amenities(_as_list(item.get("amenities"))))
        wanted = criteria["amenities"]
        if all(value in actual for value in wanted) and not criteria["unknown_amenity"]:
            return True, f"Includes the requested amenities: {', '.join(wanted)}.", None, False
        return False, None, "The documented amenities do not cover every requested feature.", False

    # Purpose is only a match when the catalog explicitly supplies purpose
    # metadata. It is never inferred from a property type or amenities.
    purpose = item.get("purpose", item.get("purposes", item.get("suitable_for")))
    actual_purpose = _text_list(purpose)
    if not actual_purpose:
        tradeoff = "Purpose fit is not documented."
        if any(value in {"rental", "investment", "income"} for value in criteria["purpose"]):
            tradeoff = "Purpose fit is not documented; rental performance and HOA costs were not estimated."
        return None, None, tradeoff, True
    if any(_contains(actual, wanted) for actual in actual_purpose for wanted in criteria["purpose"]):
        return True, f"Purpose is documented as {', '.join(actual_purpose)}.", None, False
    return False, None, "The documented purpose does not match the requested use.", False


def _flatten_candidate(candidate: Mapping[str, Any]) -> dict[str, Any]:
    flat: dict[str, Any] = {}
    development = candidate.get("development")
    structured = candidate.get("structured")
    if isinstance(development, Mapping):
        flat.update(development)
    if isinstance(structured, Mapping):
        flat.update(structured)
    flat.update({key: value for key, value in candidate.items()
                 if key not in {"development", "structured"}})
    return flat


def _item_price(item: Mapping[str, Any]) -> tuple[float, float, str] | None:
    raw = item.get("price_range")
    parsed: Mapping[str, Any] | None = None
    if isinstance(raw, str):
        parsed = normalize.parse_price_range(raw)
    elif isinstance(raw, Mapping):
        parsed = raw

    low = _number(parsed.get("min")) if parsed else None
    high = _number(parsed.get("max")) if parsed else None
    if low is None:
        low = _number(item.get("price_min", item.get("price")))
    if high is None:
        high = _number(item.get("price_max", item.get("price")))
    if low is None or high is None:
        return None
    if high < low:
        low, high = high, low

    item_currency = _currency_value(item.get("currency"))
    parsed_currency = _currency_value(parsed.get("currency")) if parsed else None
    explicit = bool(parsed and parsed.get("currency_explicit"))
    source_currency = item_currency or (parsed_currency if explicit else None)
    if source_currency is None:
        return None
    return low, high, source_currency


def _bedroom_values(item: Mapping[str, Any]) -> set[int] | None:
    direct = item.get("bedrooms")
    values: set[int] = set()
    if direct is not None:
        for value in _as_list(direct):
            number = _integer(value, "bedrooms", strict=False)
            if number is not None:
                values.add(number)
        if values:
            return values

    raw = item.get("unit_types")
    if not isinstance(raw, str) or not raw.strip():
        return None
    text = raw.casefold()
    if re.search(r"\bstudio\b", text):
        values.add(0)
    # Capture lists such as "1 & 2 Bedroom" and ranges such as "1-3 Beds",
    # not only the final number immediately before the word "bedroom".
    for match in re.finditer(
        r"((?:\d+\s*(?:&|and|,|[-–])\s*)*\d+)\s*"
        r"(?:bed(?:room)?s?|rec[aá]maras?|dormitorios?)\b",
        text,
    ):
        numbers = [int(value) for value in re.findall(r"\d+", match.group(1))]
        if "-" in match.group(1) or "–" in match.group(1):
            values.update(range(min(numbers), max(numbers) + 1))
        else:
            values.update(numbers)
    if not values:
        return None
    return values


def _data_confidence(item: Mapping[str, Any]) -> float:
    known = 0
    for field in _FIELDS:
        if field == "location":
            present = bool(_location_text(item))
        elif field == "price":
            present = _item_price(item) is not None
        elif field == "bedrooms":
            present = _bedroom_values(item) is not None
        elif field == "property_type":
            present = bool(_text(item.get("property_type")))
        elif field == "delivery_status":
            present = bool(_text(item.get("delivery_status")))
        elif field == "amenities":
            present = "amenities" in item and item.get("amenities") is not None
        else:
            present = bool(_text_list(item.get("purpose", item.get("purposes"))))
        known += int(present)
    completeness = known / len(_FIELDS)
    supplied = _number(item.get("data_confidence", item.get("confidence")))
    if supplied is not None:
        supplied = min(1.0, max(0.0, supplied))
        completeness = min(completeness, supplied)
    return round(completeness, 2)


def _amenity_preferences(value: Any) -> tuple[list[str], bool]:
    if value is None:
        return [], False
    raw_values = _as_list(value)
    known: list[str] = []
    unknown = False
    for raw in raw_values:
        if not isinstance(raw, str) or not raw.strip():
            unknown = True
            continue
        canonical = normalize.canonical_amenity(raw)
        if canonical is None:
            unknown = True
        elif canonical not in known:
            known.append(canonical)
    return known, unknown


def _hard_fields(value: Any, requested: set[str]) -> set[str]:
    if value is True:
        return set(requested)
    if isinstance(value, Mapping):
        values = [key for key, enabled in value.items() if enabled]
    elif isinstance(value, str):
        values = [value]
    else:
        values = list(value or [])
    return {
        _HARD_FIELD_ALIASES[value]
        for value in values
        if isinstance(value, str) and value in _HARD_FIELD_ALIASES
        and _HARD_FIELD_ALIASES[value] in requested
    }


def _price_bound(value: Any, field: str) -> float | None:
    if value is None:
        return None
    number = _number(value)
    if number is not None:
        if number < 0:
            raise ValueError(f"{field} cannot be negative")
        return number
    if isinstance(value, str):
        parsed = normalize.parse_price_range(value)
        number = parsed["min"] if field == "min_price" else parsed["max"]
        if number is not None:
            return number
    raise ValueError(f"{field} must be a finite number or a parseable price")


def _currency_code(value: Any) -> str:
    if not isinstance(value, str):
        raise ValueError("currency must be a supported currency code")
    code = value.strip().upper()
    if code not in _SUPPORTED_CURRENCIES:
        raise ValueError(f"unsupported currency: {value}")
    return code


def _currency_value(value: Any) -> str | None:
    if not isinstance(value, str):
        return None
    code = value.strip().upper()
    return code if code in _SUPPORTED_CURRENCIES else None


def _limit(value: Any) -> int:
    if value is None:
        return DEFAULT_LIMIT
    if isinstance(value, bool) or not isinstance(value, int) or value < 0:
        raise ValueError("limit must be a non-negative integer")
    return value


def _integer(value: Any, field: str, strict: bool = True) -> int | None:
    if value is None:
        return None
    if isinstance(value, bool):
        if strict:
            raise ValueError(f"{field} must be an integer")
        return None
    if isinstance(value, Real) and math.isfinite(float(value)) and float(value).is_integer():
        return int(value)
    if strict:
        raise ValueError(f"{field} must be an integer")
    return None


def _number(value: Any) -> float | None:
    if isinstance(value, bool) or not isinstance(value, Real):
        return None
    number = float(value)
    return number if math.isfinite(number) else None


def _values(value: Any) -> list[str]:
    if value is None:
        return []
    values = _as_list(value)
    return [_text(value) for value in values if _text(value)]


def _as_list(value: Any) -> list[Any]:
    if isinstance(value, str) or not isinstance(value, Iterable):
        return [value]
    return list(value)


def _text(value: Any) -> str:
    return value.strip().casefold() if isinstance(value, str) else ""


def _text_list(value: Any) -> list[str]:
    return [_text(part) for part in _as_list(value) if _text(part)]


def _location_text(item: Mapping[str, Any]) -> str:
    parts = [item.get("location"), item.get("zone"), item.get("region")]
    return ", ".join(part.strip() for part in parts if isinstance(part, str) and part.strip()).casefold()


def _contains(actual: str, wanted: str) -> bool:
    return wanted in actual
