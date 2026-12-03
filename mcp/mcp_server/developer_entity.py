# -*- coding: utf-8 -*-
"""Derive developer entities from what the documents already state.

A developer is an *entity* so one company can own many listings and be described
once instead of once per building. It is derived, never authoritative: the raw
name the document used stays where it was extracted, and this module only
normalises it into an identity.

Two rules matter, and both come from the rest of the pipeline:

- **A marketer is not a developer.** `developer.explicit_developer_name` already
  refuses to treat a marketer, broker, architect or property manager as the
  builder, and `clear_legacy_marketer_developer` deletes a developer field that
  merely repeats a marketer. The same rule applies here: a name only becomes a
  developer when a document states it as one.
- **Never invent a name.** Every developer carries the evidence it came from, so
  a wrong attribution is visible and correctable rather than silently applied.

Research is deliberately *not* here. This module only reports what is missing so
a separate, sourced research pass can fill gaps and refresh stale facts.
"""
from __future__ import annotations

import json
import re
import unicodedata
from collections.abc import Mapping
from typing import Any

from . import db

# Descriptors that do not identify a company. They are removed before two
# spellings are compared, so "SIMCA" and "SIMCA Desarrollos" are one developer
# and "Grupo Emerita" and "GRUPO EMÉRITA" are one developer.
_GENERIC_TOKENS = {
    "a", "and", "bienes", "by", "co", "company", "constructora", "construcciones",
    "corp", "cv", "de", "del", "desarrolladora", "desarrollos", "desarrollo",
    "developer", "developers", "e", "el", "estate", "group", "grupo", "in", "inc",
    "inmobiliaria", "inversion", "inversiones", "la", "las", "llc", "los",
    "raices", "real", "s", "sa", "sapi", "sas", "srl", "the", "y",
}

_UNKNOWN_NAMES = {"", "n/a", "na", "none", "null", "tbd", "unknown", "unknown developer", "pending"}

# A price list occasionally names one development as the *reference* for another
# ("AKUA reference"), and a model reading it returns that phrase where a company
# name belongs. These are not companies and never become entities.
_NOT_A_COMPANY = {"reference", "ref", "n/a", "sample", "example", "model", "plan",
                  "project", "development", "condo", "condos", "apartment", "villa"}

# A name longer than this is a sentence, not a company. Guards against a model
# returning a paragraph of introduction where a name belongs.
_MAX_NAME_WORDS = 6


def _fold(value: str) -> str:
    text = unicodedata.normalize("NFKD", str(value or ""))
    return "".join(char for char in text if not unicodedata.combining(char))


# Legal forms leave single letters behind once punctuation is stripped:
# "S.A. de C.V." becomes c, cocay, v. They are removed as tokens.
_LEGAL_LETTERS = {"c", "v", "s", "a", "cv", "sa", "sapi", "sas", "srl"}


def _words(value: str) -> list[str]:
    # Collapse the dotted legal forms first, so "C.V." is one token and not two
    # stray letters that then look like an identifying word.
    text = re.sub(r"\b([a-z])\.", r"\1", _fold(value).casefold())
    return re.sub(r"[^a-z0-9]+", " ", text).split()


def developer_key(name: str) -> str:
    """The comparison key: the identifying words of a name, sorted.

    Sorting makes the key order-insensitive, so "Grupo Emerita" and "Emerita
    Grupo" collapse. Returning "" means the name carried no identifying words at
    all — only legal suffixes and generic descriptors — and cannot be an entity.
    """
    identifying = [
        word for word in _words(name)
        if word not in _GENERIC_TOKENS and word not in _LEGAL_LETTERS
    ]
    return " ".join(sorted(identifying))


def developer_slug(name: str) -> str:
    """A stable, URL-safe identity for a developer's canonical name."""
    return re.sub(r"[^a-z0-9]+", "-", _fold(name).casefold()).strip("-")


def _clean_name(value: Any) -> str | None:
    name = " ".join(str(value or "").split())
    if name.casefold() in _UNKNOWN_NAMES:
        return None
    if not name or not developer_key(name):
        return None
    if len(name.split()) > _MAX_NAME_WORDS:
        return None
    # Every identifying word must be a plausible company word, not a document
    # or property term that a price list happened to capitalise.
    identifying = [word for word in _words(name) if word not in _GENERIC_TOKENS]
    if not identifying:
        return None
    # A name is rejected when *any* identifying word is a document or property
    # term. "AKUA reference" is a cross-reference in a price list, not a company;
    # a real builder is not called "reference".
    if any(word in _NOT_A_COMPANY for word in identifying):
        return None
    return name


def name_from_extractions(slug: str) -> tuple[str, dict] | None:
    """The developer a development's own documents state, with its evidence.

    Reads the stored extractions rather than calling a model: the name is already
    in them, extracted under a prompt that refuses marketers and brokers. The
    longest form wins, because "SIMCA Desarrollos" is more precise than "SIMCA"
    while both describe one company.
    """
    rows = db.get_conn().execute(
        "SELECT doc_type, data FROM extracted WHERE dev_slug=?", (slug,)
    ).fetchall()
    best: tuple[str, dict] | None = None
    for row in rows:
        try:
            data = json.loads(row["data"] or "{}")
        except (TypeError, ValueError):
            continue
        if not isinstance(data, Mapping):
            continue
        name = _clean_name(data.get("developer_name"))
        if not name:
            continue
        evidence = {
            "source": "extraction",
            "doc_type": row["doc_type"],
            "prompt_field": "developer_name",
            "as_stated": name,
            "experience_years": data.get("developer_experience_years"),
            "completed_projects": data.get("completed_projects") or [],
        }
        if best is None or len(name) > len(best[0]):
            best = (name, evidence)
    return best


def collect(slug: str) -> dict | None:
    """The developer record for one development, without writing anything."""
    found = name_from_extractions(slug)
    if not found:
        return None
    name, evidence = found
    return {
        "slug": developer_slug(name),
        "name": name,
        "key": developer_key(name),
        "evidence": evidence,
    }


def rebuild_from_cv_reads(*, apply: bool = False, logger=print) -> dict:
    """Build developer entities from the CVs that have been read.

    A CV is the developer describing itself, so it is a better source for the
    entity than a brochure credit: it names the company, states the history and
    lists what it has built. Every name here was verified against the CV text by
    `developer_cv.parse_answer`, so this only assembles what is already proven.

    Identity is the normalised company name, so two CVs from the same company -
    in different projects' folders - resolve to one developer.
    """
    reads = db.list_developer_cv_reads()
    by_key: dict[str, dict] = {}
    attributed: dict[str, str] = {}
    for read in reads:
        payload = read.get("payload") or {}
        name = _clean_name(payload.get("company_name"))
        if not name:
            continue
        key = developer_key(name)
        if not key:
            continue
        attributed[str(read.get("dev_slug"))] = key
        existing = by_key.get(key)
        record = {
            "slug": developer_slug(name),
            "name": name,
            "key": key,
            "evidence": {
                "source": "developer_cv",
                "document": read.get("document_name"),
                "dev_slug": read.get("dev_slug"),
                "years_experience": payload.get("years_experience"),
                "years_experience_quote": payload.get("years_experience_quote"),
                "completed_projects": len(payload.get("completed_projects") or []),
                "summary": payload.get("summary"),
            },
        }
        # The longer spelling is the more precise company name.
        if existing is None or len(record["name"]) > len(existing["name"]):
            by_key[key] = record

    logger(f"CV reads: {len(reads)} | developments: {len(attributed)} | "
           f"developers: {len(by_key)}")

    created = 0
    if apply:
        before = {d["slug"] for d in db.list_developers()}
        for record in by_key.values():
            db.upsert_developer_entity(
                key=record["key"], slug=record["slug"], name=record["name"],
                evidence=record["evidence"])
        created = len({d["slug"] for d in db.list_developers()} - before)
    return {"reads": len(reads), "developments": len(attributed),
            "developers": len(by_key), "created": created,
            "records": list(by_key.values())}


def rebuild(*, apply: bool = False, logger=print) -> dict:
    """Build developer entities for every development whose documents name one.

    Idempotent. Re-running after a re-extraction updates the names and moves a
    development from one developer to another when a better reading appears; it
    never deletes a development or edits the catalogue.
    """
    slugs = [str(row["slug"]) for row in db.get_conn().execute("SELECT slug FROM developments")]
    found: dict[str, dict] = {}
    attributed: dict[str, str] = {}
    missing: list[str] = []

    for slug in slugs:
        record = collect(slug)
        if not record:
            missing.append(slug)
            continue
        attributed[slug] = record["key"]
        existing = found.get(record["key"])
        # Keep the most specific spelling as the canonical name.
        if existing is None or len(record["name"]) > len(existing["name"]):
            found[record["key"]] = record

    logger(f"developments: {len(slugs)} | named: {len(attributed)} | "
           f"distinct developers: {len(found)} | unnamed: {len(missing)}")

    if apply:
        for key, record in found.items():
            db.upsert_developer_entity(
                key=key,
                slug=record["slug"],
                name=record["name"],
                evidence=record["evidence"],
            )
    return {
        "developments": len(slugs),
        "named": len(attributed),
        "developers": len(found),
        "missing": missing,
        "records": list(found.values()),
    }
