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

from . import db, developer, document_reads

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

# Words that describe a kind of business rather than a particular one. A name that
# reduces to only these cannot identify a company, so it must never become an
# entity: "Inversiones Capital" reduces to `capital`, which would otherwise merge
# with every other company whose name contains that word.
_BUSINESS_WORDS = {
    "capital", "inversiones", "investment", "investments", "fund", "fondo",
    "partners", "socios", "holding", "ventures", "properties", "propiedades",
    "residences", "residencial", "bienes", "raices", "equity", "asset", "assets",
    "management", "servicios", "services", "soluciones", "solutions",
    # Adjectives that describe a business rather than name one.
    "urbana", "urbano", "urbano", "inmobiliaria", "inmobiliario", "arquitectos",
    "arquitectura", "construcciones", "constructora", "edificaciones", "obras",
}

# Places a developer is named after. Too weak to merge two companies on: a name
# that reduces to one of these could belong to anyone building in that city.
_PLACE_NAMES = {
    "tulum", "cancun", "cancún", "playa", "carmen", "solidaridad", "cozumel",
    "bacalar", "merida", "mérida", "puerto", "morelos", "riviera", "maya",
    "mexico", "méxico", "quintana", "roo", "yucatan", "yucatán", "caribe",
}

# A price list occasionally names one development as the *reference* for another
# ("AKUA reference"), and a model reading it returns that phrase where a company
# name belongs. These are not companies and never become entities.
# Words that are never a company name on their own. "development" and "group"
# used to be here, which rejected real builders called "PRESTIGIA DEVELOPMENT" and
# "BLACK DEVELOPMENT GROUP" — two CVs that named their company and were discarded.
# A document or property term is only disqualifying when it is the *whole* name;
# inside a longer name it is ordinary company vocabulary. See `_clean_name`.
_NOT_A_COMPANY_ALONE = {"reference", "ref", "n/a", "sample", "example", "model", "plan",
                        "project", "development", "condo", "condos", "apartment", "villa",
                        "desarrolladora", "desarrollador", "developer"}
# Words that end a cross-reference ("AKUA reference"), never a company name.
_TRAILING_DOCUMENT_WORDS = {"reference", "ref", "n/a", "sample", "example", "plan",
                            "project", "condo", "condos", "apartment", "villa"}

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


def same_developer(left: str, right: str) -> bool:
    """Whether two spellings name one company, for the purpose of merging entities.

    Stricter than `developer.developer_names_match`, and deliberately so. That
    matcher answers "may this name refer to this known developer?" on a write path,
    where a permissive subset test is safe. Used to *create* entities it is too
    loose: it strips a legal suffix and then matches on subset, so
    "Tulum Real Estate" and "Tulum Developments" collapse into one company purely
    because both contain a place name.

    So the identifying words must match, with two expansions allowed:
    an added identifying word ("ACU" -> "ACU Desarrollos", "GIRA" -> "GIRA Capital
    Inmobiliario") only when the shorter name's words are all present and they are
    not a bare place name, and an identical word set in any order.
    """
    left_key, right_key = developer_key(left), developer_key(right)
    if not left_key or not right_key:
        return False
    if left_key == right_key:
        return True
    left_words, right_words = set(left_key.split()), set(right_key.split())
    shorter, longer = (left_words, right_words) if len(left_words) <= len(right_words) else (right_words, left_words)
    if not shorter <= longer:
        return False
    # A single word is too weak to merge on unless it is a distinctive name.
    # "ACU" is a company; "Tulum" is a place, and "capital" is a kind of business —
    # merging on either would fold unrelated companies together.
    if len(shorter) == 1:
        only = next(iter(shorter))
        return (only not in _PLACE_NAMES and only not in _BUSINESS_WORDS
                and len(only) >= 3)
    # Any remaining word that is only a kind of business must not be doing the
    # identification on its own ("GRUPO URBANA" vs "GRUPO CONTRATA URBANA").
    if shorter & _BUSINESS_WORDS and len(shorter - _BUSINESS_WORDS) == 0:
        return False
    return True


def canonical_key(name: str, known: dict[str, str]) -> str:
    """The key a name belongs to, reusing an existing entity when it matches one.

    `known` maps an existing key to the canonical name it was created from, so a
    later CV spelling "ACU Developments" lands on the entity "ACU Desarrollos"
    rather than creating a second developer for the same company.
    """
    for key, canonical in known.items():
        if same_developer(name, canonical):
            return key
    return developer_key(name)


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
    # A name made only of business words names no company in particular.
    if all(word in _BUSINESS_WORDS for word in identifying):
        return None
    # A name is rejected when it ends in a document label: "AKUA reference" and
    # "AKUA plan" are cross-references in a price list, not companies, and a real
    # builder never puts those last. Rejecting on *any* such word instead discarded
    # real builders — "PRESTIGIA DEVELOPMENT", "BLACK DEVELOPMENT GROUP" — because
    # "development" is both a document label and ordinary company vocabulary.
    if identifying[-1] in _TRAILING_DOCUMENT_WORDS:
        return None
    # A name that identifies nobody is not a company: all business words, or a
    # single word that is only a document label.
    if all(word in _NOT_A_COMPANY_ALONE for word in identifying) and len(identifying) == 1:
        return None
    return name


def _source_key(slug, fid, role):
    doc = db.get_document_by_drive_id(slug, fid)
    if (doc and bool(doc.get("publicly_shareable"))
            and db.public_source(doc)
            and (doc.get("doc_type_override") or doc["doc_type"]) == role):
        return document_reads.key(doc)


def current_link(slug):
    """Retain old attribution rows for audit, but withhold unproven links."""
    link = db.get_development_developer(slug)
    if not link or link["evidence_kind"] != "developer_cv":
        return link
    try:
        evidence = json.loads(link["evidence_json"])
    except (TypeError, ValueError):
        return None
    if not isinstance(evidence, dict):
        return None
    content = evidence.get("content_key")
    if content and content == _source_key(slug, evidence.get("drive_file_id"), evidence.get("doc_type")):
        return link


def name_from_extractions(slug: str) -> tuple[str, dict] | None:
    """The developer a development's own documents state, with its evidence.

    Reads the stored extractions rather than calling a model: the name is already
    in them, extracted under a prompt that refuses marketers and brokers. The
    longest form wins, because "SIMCA Desarrollos" is more precise than "SIMCA"
    while both describe one company.
    """
    rows = db.get_conn().execute(
        """SELECT e.doc_type, e.drive_file_id, e.data FROM extracted e
           JOIN documents d USING (dev_slug,drive_file_id)
           WHERE e.dev_slug=? AND d.publicly_shareable=1
             AND lower(trim(coalesce(d.relevance,''))) NOT IN ('mismatch','review')
             AND e.doc_type=coalesce(nullif(d.doc_type_override,''),d.doc_type)
             AND e.document_hash=coalesce(nullif(d.md5,''),nullif(d.modified_time,''))""", (slug,)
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
            "drive_file_id": row["drive_file_id"],
            "content_key": _source_key(slug, row["drive_file_id"], row["doc_type"]),
            "doc_type": row["doc_type"],
            "prompt_field": "developer_name",
            "as_stated": name,
            "experience_years": data.get("developer_experience_years"),
            "completed_projects": data.get("completed_projects") or [],
        }
        if best is None or len(name) > len(best[0]):
            best = (name, evidence)
    return best


def name_from_cv_reads(slug: str) -> tuple[str, dict] | None:
    """The developer a read CV for this development states, with its evidence.

    A CV is the developer describing itself, so its answer outranks a brochure
    credit. `developer_cv_reads` holds one row per document already read and
    verified against the CV text; it was used to build entities but never to
    attribute a development, which is why 105 developments with a named CV had no
    developer on their listing.
    """
    rows = db.get_conn().execute(
        "SELECT drive_file_id, document_name, payload_json FROM developer_cv_reads WHERE dev_slug=?",
        (slug,),
    ).fetchall()
    best: tuple[str, dict] | None = None
    for row in rows:
        try:
            payload = json.loads(row["payload_json"] or "{}")
        except (TypeError, ValueError):
            continue
        if (not isinstance(payload, Mapping) or not payload.get("content_key")
                or payload["content_key"] != _source_key(slug, row["drive_file_id"], "developer_profile")):
            continue
        name = _clean_name(payload.get("company_name"))
        if not name:
            continue
        evidence = {
            "source": "developer_cv",
            "doc_type": "developer_profile",
            "drive_file_id": row["drive_file_id"],
            "content_key": payload["content_key"],
            "document": row["document_name"],
            "prompt_field": "company_name",
            "as_stated": name,
            "years_experience": payload.get("years_experience"),
            "completed_projects": payload.get("completed_projects") or [],
        }
        if best is None or len(name) > len(best[0]):
            best = (name, evidence)
    return best


def collect(slug: str) -> dict | None:
    """The developer record for one development, without writing anything.

    A read CV wins over an extraction field: the CV is the company's own account
    of itself, and its name was verified against the CV text. The extraction
    path stays as the fallback for developments with no CV.
    """
    found = name_from_cv_reads(slug) or name_from_extractions(slug)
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
    known = {str(d["normalized_name"]): str(d["name"]) for d in db.list_developers()
             if d.get("normalized_name") and d.get("name")}
    for read in reads:
        payload = read.get("payload") or {}
        if (not payload.get("content_key") or payload["content_key"] != _source_key(
                read["dev_slug"], read["drive_file_id"], "developer_profile")):
            continue
        name = _clean_name(payload.get("company_name"))
        if not name:
            continue
        key = canonical_key(name, {k: v for k, v in known.items() if k in by_key})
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
                "drive_file_id": read["drive_file_id"],
                "content_key": payload["content_key"],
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
        # Write under the canonical key so two spellings update one row. The table
        # is keyed by slug, so a short spelling that mapped onto an existing entity
        # writes to that entity's slug rather than creating a second developer.
        canonical_slug = {key: record["slug"] for key, record in by_key.items()}
        for key in by_key:
            for existing in db.list_developers():
                if existing.get("normalized_name") == key and existing.get("slug"):
                    canonical_slug[key] = str(existing["slug"])
                    break
        before = {d["slug"] for d in db.list_developers()}
        for key, record in by_key.items():
            db.upsert_developer_entity(
                key=key, slug=canonical_slug[key], name=record["name"],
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
    evidence_by_slug = {}
    attributed: dict[str, str] = {}
    missing: list[str] = []

    for slug in slugs:
        record = collect(slug)
        if not record:
            missing.append(slug)
            continue
        attributed[slug] = record["key"]
        evidence_by_slug[slug] = record["evidence"]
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
        # Persist the attribution, not just the entities. Without this a developer
        # proven from a CV existed as a row and never reached the development, so
        # the listing payload the consumers read carried no developer at all —
        # 102 developments were affected. Keep historical links for audit;
        # current_link checks the development's own evidence at projection.
        entity_slug = {}
        for developer in db.list_developers():
            if developer.get("normalized_name"):
                entity_slug[str(developer["normalized_name"])] = str(developer["slug"])
        for slug, key in attributed.items():
            target = entity_slug.get(key)
            if not target:
                continue
            record = found.get(key) or {}
            db.set_development_developer(
                slug,
                developer_slug=target,
                evidence_kind="developer_cv",
                evidence=dict(evidence_by_slug[slug], developer=record.get("name")),
            )
    return {
        "developments": len(slugs),
        "named": len(attributed),
        "developers": len(found),
        "missing": missing,
        "attributed": attributed,
        "records": list(found.values()),
    }
