"""Locale-safe translation helpers for City brochure Rich Text fragments.

Only text nodes and a small set of human-readable attributes are translated.
HTML structure, links, image sources, numeric values, and explicitly marked
source/article titles remain intact.
"""
from __future__ import annotations

from collections.abc import Callable, Mapping, Sequence
from typing import Any

from bs4 import BeautifulSoup, Comment, NavigableString, Tag


class CityBrochureLocalizationError(ValueError):
    """Raised when a requested locale fragment is missing or incomplete."""


_SKIP_TAGS = frozenset({"script", "style", "code", "pre", "time"})
_TRANSLATABLE_ATTRIBUTES = ("alt", "aria-label", "aria-description", "placeholder", "title")
_NO_TRANSLATE_CLASS = "ci-no-translate"


def _skip_node(node: Any) -> bool:
    current = node if isinstance(node, Tag) else getattr(node, "parent", None)
    while isinstance(current, Tag):
        if current.name in _SKIP_TAGS:
            return True
        classes = current.get("class") or []
        if isinstance(classes, str):
            classes = classes.split()
        if _NO_TRANSLATE_CLASS in classes or str(current.get("translate") or "").lower() == "no":
            return True
        current = current.parent
    return False


def translate_html_fields(
    fields: Mapping[str, str],
    translate_batch: Callable[[list[str]], Sequence[str]],
    *,
    batch_size: int = 60,
) -> dict[str, str]:
    """Translate HTML fragments while preserving their markup and destinations.

    ``translate_batch`` receives plain text values and must return exactly one
    non-empty translated string per input. Exceptions and incomplete results
    fail closed; English content is never silently presented as the Spanish
    variant.
    """
    if not isinstance(fields, Mapping):
        raise TypeError("fields must be a mapping of CMS slugs to HTML strings")
    if batch_size < 1:
        raise ValueError("batch_size must be positive")

    soups: dict[str, BeautifulSoup] = {}
    slots: list[tuple[str, Any, str | None, str, str, int]] = []
    unique_text: list[str] = []
    text_indexes: dict[str, int] = {}

    def register(field: str, node: Any, attribute: str | None, value: str, prefix: str = "", suffix: str = "") -> None:
        clean = value.strip()
        if not clean or not any(character.isalpha() for character in clean):
            return
        index = text_indexes.get(clean)
        if index is None:
            index = len(unique_text)
            text_indexes[clean] = index
            unique_text.append(clean)
        if attribute is not None:
            node.attrs[attribute] = f"__CI_TRANSLATE_{index}__"
        else:
            marker_node = NavigableString(f"{prefix}__CI_TRANSLATE_{index}__{suffix}")
            node.replace_with(marker_node)
            node = marker_node
        slots.append((field, node, attribute, prefix, suffix, index))

    for field, markup in fields.items():
        if not isinstance(field, str) or not isinstance(markup, str):
            raise CityBrochureLocalizationError("localized Rich Text fields must have string slugs and HTML values")
        soup = BeautifulSoup(markup, "html.parser")
        soups[field] = soup
        for node in list(soup.find_all(string=True)):
            if isinstance(node, Comment) or _skip_node(node):
                continue
            original = str(node)
            trimmed = original.strip()
            if not trimmed:
                continue
            prefix = original[: len(original) - len(original.lstrip())]
            suffix = original[len(original.rstrip()):]
            register(field, node, None, trimmed, prefix, suffix)
        for tag in soup.find_all(True):
            if _skip_node(tag):
                continue
            for attribute in _TRANSLATABLE_ATTRIBUTES:
                value = tag.get(attribute)
                if isinstance(value, str) and value.strip():
                    register(field, tag, attribute, value)

    translations: list[str] = []
    for start in range(0, len(unique_text), batch_size):
        batch = unique_text[start : start + batch_size]
        translated = translate_batch(batch)
        if not isinstance(translated, Sequence) or isinstance(translated, (str, bytes)) or len(translated) != len(batch):
            raise CityBrochureLocalizationError("translator returned a different number of strings than requested")
        for value in translated:
            if not isinstance(value, str) or not value.strip():
                raise CityBrochureLocalizationError("translator returned an empty or non-text translation")
            translations.append(value.strip())

    # Restore text in their original contexts. Attribute destinations such as
    # href/src are never collected, and data-ci-no-translate source titles stay
    # in the publisher's original language.
    for _field, node, attribute, prefix, suffix, index in slots:
        try:
            value = translations[index]
        except IndexError as exc:
            raise CityBrochureLocalizationError("translation marker could not be resolved") from exc
        if attribute is not None:
            node.attrs[attribute] = value
        else:
            node.replace_with(NavigableString(f"{prefix}{value}{suffix}"))

    return {field: str(soup) for field, soup in soups.items()}
