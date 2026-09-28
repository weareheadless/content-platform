# -*- coding: utf-8 -*-
"""Helpers for keeping developer identity separate from marketer metadata."""
from __future__ import annotations

from collections.abc import Mapping
from typing import Any


_UNKNOWN_NAMES = {
    "",
    "n/a",
    "na",
    "none",
    "null",
    "tbd",
    "unknown",
    "unknown developer",
    "pending",
}


def _clean(value: Any) -> str:
    return " ".join(str(value or "").split())


def explicit_developer_name(dev: Mapping[str, Any] | None) -> str | None:
    """Return a name from an explicitly developer-labelled source only."""
    if not isinstance(dev, Mapping):
        return None

    candidates = [dev.get("developer"), dev.get("developer_name")]
    details = dev.get("developer_details")
    if isinstance(details, Mapping):
        candidates.append(details.get("name"))

    for value in candidates:
        name = _clean(value)
        if name and name.casefold() not in _UNKNOWN_NAMES:
            return name
    return None


def clear_legacy_marketer_developer(dev: Mapping[str, Any] | None,
                                    current_fields: Mapping[str, Any] | None,
                                    *, developer_field: str = "developer") -> dict:
    """Clear a developer field only when it exactly contains the marketer.

    ``current_fields`` may use a resolved external field slug rather than the
    logical ``developer`` name used by the catalog.
    """
    if explicit_developer_name(dev) or not isinstance(dev, Mapping):
        return {}
    if not isinstance(current_fields, Mapping):
        return {}

    current = _clean(current_fields.get(developer_field))
    marketer = _clean(dev.get("marketer"))
    if current and marketer and current.casefold() == marketer.casefold():
        return {developer_field: None}
    return {}
