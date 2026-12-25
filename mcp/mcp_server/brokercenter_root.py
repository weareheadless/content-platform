# -*- coding: utf-8 -*-
"""BrokerCenter is the root of the catalogue, and this is the crawl of it.

It is not a Drive folder. `brokercenter.net/basetotal/` is a public page with one
table row per development, and each row carries the developer's Drive link. That
the pipeline called it a "root crawl" is fair — the page *is* the root — but the
mechanism is an HTTP scrape, not a Drive walk, and the weekly cron already does
it (`sync_basetotal.py` → `data/basetotal_snapshot.json`).

What was missing is not the fetch. It is the **reconciliation**: the snapshot is
written and then nothing compares it to what the catalog holds, so a development
that disappears from the page, or whose Drive folder moves, leaves no trace.

This module does that comparison and nothing else. It answers, for every
root-sourced development:

- `present` — BrokerCenter still lists it, and the Drive folder is unchanged;
- `moved`   — still listed, but the Drive link now points somewhere else;
- `absent`  — no longer listed;
- and, separately, which rows are new to the page.

Two facts about this source shape the rules:

**Names are the only stable key.** Drive ids change when a developer reorganises
their sharing; the row's name is what persists. Matching is normalised
(casefold, accents, punctuation, whitespace) because "Casa KA'A" and "Casa Kaa"
are the same development and neither is a rename.

**Several developments can share one folder.** A developer may publish five
developments under one Drive root — `akua`, `akua-reserve` and `amaru` all point
at the same folder today. That means a changed folder id is *not* automatically a
move: if the new id is already claimed by another development, the correct
reading is "these are siblings in a shared drive", and re-pointing them would
merge three listings into one source. Those cases are reported, never applied.

Nothing here removes, archives or republishes. `apply()` writes source presence
(mark stale / mark present) through `source_presence`, which is itself forbidden
from archiving, and a crawl whose coverage is too low is refused outright.
"""
from __future__ import annotations

import json
import logging
import re
import unicodedata
from dataclasses import dataclass, field
from pathlib import Path

import requests
from bs4 import BeautifulSoup

from . import config, db, source_presence

log = logging.getLogger(__name__)

BASE_URL = "https://brokercenter.net/basetotal/"
HEADERS = {
    "User-Agent": ("Mozilla/5.0 (X11; Linux x86_64) AppleWebKit/537.36 "
                   "(KHTML, like Gecko) Chrome/120.0.0.0 Safari/537.36"),
    "Accept": "text/html,application/xhtml+xml,application/xml;q=0.9,image/webp,*/*;q=0.8",
    "Accept-Language": "en-US,en;q=0.5",
}
FOLDER_RE = re.compile(r"/folders/([A-Za-z0-9_-]{10,})")


@dataclass
class Row:
    name: str
    drive_url: str
    delivery: str
    zone: str
    marketer: str

    @property
    def folder_id(self) -> str:
        match = FOLDER_RE.search(self.drive_url or "")
        return match.group(1) if match else ""


@dataclass
class Crawl:
    rows: list[Row] = field(default_factory=list)
    fetched_at: str | None = None

    @property
    def by_name(self) -> dict[str, Row]:
        out: dict[str, Row] = {}
        for row in self.rows:
            out.setdefault(normalise_name(row.name), row)
        return out

    def folder_owners(self) -> dict[str, list[str]]:
        """folder id -> the names that claim it, so a shared drive is visible."""
        owners: dict[str, list[str]] = {}
        for row in self.rows:
            if row.folder_id:
                owners.setdefault(row.folder_id, []).append(row.name)
        return owners


def normalise_name(value: object) -> str:
    """Case, accents, punctuation and spacing are not part of a name's identity.

    Apostrophes are removed rather than treated as separators: "Casa KA'A" and
    "Casa Kaa" are the same development, and splitting the first into "ka a"
    would make a rename read as a different listing.

    Standalone accent characters (`´`, U+00B4) are removed *before*
    decomposition: NFKD expands one into a space plus a combining mark, which
    would otherwise survive the combining filter as a word boundary. Combining
    marks are then dropped after decomposition, which handles a precomposed `á`.
    """
    raw = str(value or "").replace("\u00b4", "").replace("\u02bc", "").replace("\u2019", "")
    raw = raw.replace("'", "").replace("`", "")
    text = unicodedata.normalize("NFKD", raw)
    text = "".join(ch for ch in text if not unicodedata.combining(ch))
    text = text.encode("ascii", "ignore").decode()
    text = text.casefold().replace("–", "-").replace("—", "-")
    text = re.sub(r"[^a-z0-9]+", " ", text)
    return " ".join(text.split())


def fetch(timeout: int = 60) -> Crawl:
    """Fetch and parse the BrokerCenter table. Raises if the page is unusable.

    A failure must raise rather than return an empty crawl: an empty row list
    reconciles as "every development vanished", which is the most damaging
    possible misreading of a network error.
    """
    response = requests.get(BASE_URL, headers=HEADERS, timeout=timeout)
    response.raise_for_status()
    soup = BeautifulSoup(response.text, "html.parser")
    table = soup.find("table")
    if table is None:
        raise RuntimeError("BrokerCenter page has no table")
    body = table.find("tbody")
    if body is None:
        raise RuntimeError("BrokerCenter table has no tbody")

    rows: list[Row] = []
    for tr in body.find_all("tr"):
        cells = tr.find_all("td")
        if len(cells) < 8:
            continue
        link = cells[7].find("a", href=True)
        name = cells[2].get_text(" ", strip=True)
        if not name:
            continue
        rows.append(Row(
            name=name,
            drive_url=link["href"].strip() if link else "",
            delivery=cells[3].get_text(" ", strip=True),
            zone=cells[4].get_text(" ", strip=True),
            marketer=cells[6].get_text(" ", strip=True),
        ))
    if not rows:
        raise RuntimeError("BrokerCenter page parsed to zero rows")
    return Crawl(rows=rows)


def load_snapshot(path: Path | None = None) -> Crawl:
    """Read the weekly snapshot as a crawl, so no network call is needed."""
    path = path or config.BASETOTAL_SNAPSHOT
    data = json.loads(Path(path).read_text(encoding="utf-8"))
    rows = []
    for key, dev in (data.get("developments") or {}).items():
        rows.append(Row(
            name=str(dev.get("name") or key),
            drive_url=str(dev.get("drive_url") or ""),
            delivery=str(dev.get("delivery") or ""),
            zone=str(dev.get("zone") or ""),
            marketer=str(dev.get("marketer") or ""),
        ))
    return Crawl(rows=rows, fetched_at=data.get("scraped_at"))


def reconcile(crawl: Crawl) -> dict:
    """Compare one crawl to the catalog. Pure: reads, never writes.

    Returns four groups plus the shared-folder conflicts that make a "move"
    unsafe to apply.
    """
    rows = crawl.by_name
    owners = crawl.folder_owners()
    developments = [d for d in db.list_developments(limit=100_000)
                    if source_presence.root_sourced(d)]

    present, moved, absent, conflicts = [], [], [], []
    for dev in developments:
        row = rows.get(normalise_name(dev.get("name")))
        if row is None:
            absent.append(dev["slug"])
            continue
        mapping = db.get_current_drive_mapping(dev["slug"]) or {}
        stored = mapping.get("folder_id") or dev.get("drive_folder_id") or ""
        if not row.folder_id or not stored or row.folder_id == stored:
            present.append(dev["slug"])
            continue
        claimants = [name for name in owners.get(row.folder_id, [])
                     if normalise_name(name) != normalise_name(dev.get("name"))]
        if claimants:
            # The new folder is shared with other developments: this is a shared
            # drive root, not this development's own folder. Re-pointing would
            # make three listings read one source.
            conflicts.append({
                "slug": dev["slug"], "name": dev.get("name"),
                "stored": stored, "listed": row.folder_id,
                "shared_with": claimants,
            })
        else:
            moved.append({
                "slug": dev["slug"], "name": dev.get("name"),
                "stored": stored, "listed": row.folder_id,
                "mapping_state": mapping.get("mapping_state"),
            })

    catalogued = {normalise_name(d.get("name")) for d in db.list_developments(limit=100_000)}
    new = [{"name": row.name, "drive_url": row.drive_url, "zone": row.zone,
            "shared": len(owners.get(row.folder_id, [])) > 1}
           for key, row in rows.items() if key not in catalogued]

    return {
        "crawled_at": crawl.fetched_at,
        "rows": len(crawl.rows),
        "with_drive": sum(1 for row in crawl.rows if row.folder_id),
        "present": present,
        "moved": moved,
        "absent": absent,
        "new": new,
        "shared_folder_conflicts": conflicts,
        "counts": {
            "present": len(present), "moved": len(moved),
            "absent": len(absent), "new": len(new),
            "shared_folder_conflicts": len(conflicts),
        },
    }


def apply(report: dict, *, as_of: str | None = None,
          minimum_coverage: float = 0.5) -> dict:
    """Write source presence from a reconciliation report.

    Only `present` and `absent` are applied. `moved` is reported because
    re-pointing a mapping is a separate, reviewed decision — the mapping is what
    the scanner reads, and silently changing it would swap the source of a live
    listing. Conflicts are never applied at all.

    **Moved and conflicting developments count as present.** They are still
    listed by BrokerCenter; only the folder behind them differs. Passing just the
    unchanged rows would mark every moved development stale, which is the same
    error as reading a rename as a deletion.
    """
    root_sourced = {d["slug"] for d in db.list_developments(limit=100_000)
                    if source_presence.root_sourced(d)}
    found = set(report.get("present") or [])
    found |= {item["slug"] for item in report.get("moved") or []}
    found |= {item["slug"] for item in report.get("shared_folder_conflicts") or []}
    coverage = len(found) / max(len(root_sourced), 1)
    if coverage < minimum_coverage:
        raise source_presence.SourceStateError(
            f"refusing to apply a crawl that accounts for {len(found)} of "
            f"{len(root_sourced)} root-sourced developments ({coverage:.0%})"
        )
    result = source_presence.refresh_from_root(
        found, as_of=as_of, minimum_coverage=minimum_coverage,
    )
    return {**result, "coverage": coverage, "applied_moves": 0,
            "reported_moves": len(report.get("moved") or [])}


def admit_new(report: dict) -> dict:
    """Create a candidate for each new BrokerCenter row that has its own folder.

    `create_candidate` queues `verify_mapping`; the worker then promotes,
    ingests and extracts a clean development root by itself. A row without a
    Drive link, or whose folder is a drive shared with other rows, is skipped:
    four listings must not read one source.
    """
    from . import development_service

    admitted, skipped, failed = [], [], []
    for item in report.get("new") or []:
        if not FOLDER_RE.search(item.get("drive_url") or "") or item.get("shared"):
            skipped.append(item["name"])
            continue
        try:
            result = development_service.create_candidate(
                item["name"], item["drive_url"], source="basetotal",
                metadata={"zone": item.get("zone")} if item.get("zone") else None,
                actor="brokercenter-discovery",
            )
        except ValueError as exc:
            failed.append({"name": item["name"], "error": str(exc)[:200]})
            continue
        admitted.append(result["development"]["slug"])
    return {"admitted": admitted, "skipped": skipped, "failed": failed}


def summary_text(report: dict) -> str:
    counts = report["counts"]
    lines = [
        f"BrokerCenter rows      : {report['rows']} ({report['with_drive']} with a Drive link)",
        f"  present              : {counts['present']}",
        f"  moved folder         : {counts['moved']}",
        f"  absent               : {counts['absent']}",
        f"  new to the page      : {counts['new']}",
        f"  shared-folder issues : {counts['shared_folder_conflicts']}",
    ]
    return "\n".join(lines)
