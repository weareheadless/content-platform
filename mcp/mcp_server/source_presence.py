# -*- coding: utf-8 -*-
"""A development that leaves the source stays listed, and says it is stale.

BrokerCenter is the root of the catalogue, and it is a mess: a shared folder may
contain five developments from the same developer, folders are renamed, and a
developer may stop sharing one development while continuing to share another.
None of that is a reason to remove a listing. A buyer searching for a building
that still exists should find it, with an honest statement that current
information is not available — not a 404.

So this module never deletes and never archives. It answers one question for the
pipeline: *is this development's source still present?* and records the dated
answer so the page and the freshness gate can use it.

The three states a development can be in with respect to its source:

- `present`  — BrokerCenter still shares it; the scanner reads it normally.
- `stale`    — it is absent from BrokerCenter, or its folder no longer answers.
               The listing stays published, and the page says current information
               is not available. **This is not a judgement about the company.**
- `untouched` — it did not come from BrokerCenter at all (`dev_data`,
               `sub_development`, `rental_drive_url`, `manual`), so a BrokerCenter
               sync has no opinion about it.

Removal is a separate, explicit, confirmed operator action
(`development_service.archive_development_record`). A scanner must never do it,
because a folder we cannot read is not a business that has stopped existing, and
the two are indistinguishable from Drive's answer alone.
"""
from __future__ import annotations

import json
from dataclasses import dataclass

from . import db

# Sources whose presence is decided by crawling BrokerCenter. Anything else is
# untouched by a root sync: it either came from a person, from a per-development
# seed, or from a parent folder's structure.
ROOT_SOURCED = {"basetotal", "basetotal+dev_data"}

PRESENT = "present"
STALE = "stale"
UNTOUCHED = "untouched"

# The copy the page shows. It states what we know — that the source is not
# currently sharing — and never guesses why. "Stopped, done, bankrupted" are not
# ours to say.
STALE_NOTICE = {
    "en": "Current information for this development is not being shared right now. "
          "The details below are the most recent we hold, and prices may have changed.",
    "es": "La información actual de este desarrollo no se está compartiendo en este momento. "
          "Los detalles a continuación son los más recientes que tenemos y los precios pueden haber cambiado.",
}


class SourceStateError(ValueError):
    """A state change that would remove a listing, refused by design."""


@dataclass
class SourceState:
    slug: str
    state: str
    as_of: str | None
    reason: str

    @property
    def stays_listed(self) -> bool:
        """A development is never unpublished because its source went away."""
        return True


def root_sourced(development: dict) -> bool:
    """Whether BrokerCenter is the authority on this development's presence."""
    source = str(development.get("canonical_source") or development.get("source") or "").strip()
    return source in ROOT_SOURCED


def mark_stale(slug: str, *, reason: str, as_of: str | None = None) -> dict:
    """Record that a development's source is no longer sharing, and keep listing it.

    Deliberately does **not** touch `lifecycle_state`, `seed_policy`, the drive
    mapping, or any content. The listing stays live and complete; only its
    freshness becomes expired, which is what makes the page say current
    information is unavailable.
    """
    development = db.get_development(slug)
    if not development:
        raise ValueError(f"unknown development: {slug}")
    state = db.mark_development_source_stale(
        slug,
        reason=reason,
        as_of=as_of,
        canonical_source=str(development.get("canonical_source") or development.get("source") or ""),
    )
    return {"slug": slug, "state": STALE, **state}


def refresh_from_root(root_slugs: set[str], *, as_of: str | None = None) -> dict:
    """Reconcile every development against one BrokerCenter crawl.

    `root_slugs` is the set of developments the root crawl found. Only rows whose
    authority is BrokerCenter are considered; everything else is left alone. This
    is a pure reconciliation — it never removes, so running it twice is safe.
    """
    present, stale, untouched = [], [], []
    for row in db.get_conn().execute(
        "SELECT slug, canonical_source, source, data_state FROM developments"
    ):
        development = dict(row)
        slug = str(development["slug"])
        if not root_sourced(development):
            untouched.append(slug)
            continue
        if slug in root_slugs:
            present.append(slug)
            db.mark_development_source_present(slug)
        else:
            stale.append(slug)
            db.mark_development_source_stale(
                slug, reason="absent from the latest BrokerCenter crawl", as_of=as_of,
                canonical_source=str(development.get("canonical_source") or ""),
            )
    return {
        "present": present,
        "stale": stale,
        "untouched": untouched,
        "counts": {"present": len(present), "stale": len(stale), "untouched": len(untouched)},
    }


def refused_removal(slug: str, action: str) -> SourceStateError:
    """The error a caller gets when it tries to remove a listing for a stale source.

    Kept as a named function so the refusal reads the same everywhere it can
    happen, and so the reason is recorded in one place.
    """
    return SourceStateError(
        f"{action} refused for {slug}: a source that is not sharing is indistinguishable "
        "from a source we cannot read, so the listing stays with a stale notice. "
        "Removal is an explicit owner action with a confirmation and a reason."
    )


def notice(locale: str = "en") -> str:
    """The page text for a stale listing, in the requested locale."""
    return STALE_NOTICE.get(locale, STALE_NOTICE["en"])
