# -*- coding: utf-8 -*-
"""Helpers for keeping developer identity separate from marketer metadata."""
from __future__ import annotations

import re
import unicodedata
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


# Legal suffixes and generic descriptors do not identify a company. They are
# removed before comparing two spellings of the same developer.
_GENERIC_NAME_TOKENS = {
    "a", "and", "arquitectura", "bienes", "by", "capital", "co", "company",
    "construcciones", "constructora", "corp", "cv", "de", "del", "desarrolladora",
    "desarrollos", "desarrollo", "developer", "developers", "e", "el", "estate",
    "group", "grupo", "in", "inc", "inmobiliaria", "interiorismo", "inversion",
    "inversiones", "la", "las", "llc", "los", "raices", "real", "s", "sa", "sapi",
    "sas", "srl", "the", "y",
}


def _name_tokens(value: str | None) -> tuple[str, set[str]]:
    text = unicodedata.normalize("NFKD", str(value or ""))
    text = "".join(char for char in text if not unicodedata.combining(char))
    normalized = " ".join(re.sub(r"[^a-z0-9]+", " ", text.casefold()).split())
    tokens = {
        token for token in normalized.split()
        if token not in _GENERIC_NAME_TOKENS
    }
    return normalized, tokens


def developer_names_match(supplied: str | None, generated: str | None) -> bool:
    """Whether two names can identify the same developer.

    Search and writing routinely expand a name ("Urban Homes" -> "Urban Homes
    Developers"), add a group prefix ("Endemico" -> "Grupo Endemico"), or
    append a legal suffix. Those are the same company. A different company, or
    a sentence that is not a name at all, must still be rejected.
    """
    if not supplied or not generated:
        return True
    supplied_text, supplied_tokens = _name_tokens(supplied)
    generated_text, generated_tokens = _name_tokens(generated)
    if not supplied_text or not generated_text:
        return True
    if supplied_text == generated_text:
        return True
    if supplied_text in generated_text or generated_text in supplied_text:
        return True
    if supplied_tokens and generated_tokens:
        return supplied_tokens <= generated_tokens or generated_tokens <= supplied_tokens
    return False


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
