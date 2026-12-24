# -*- coding: utf-8 -*-
"""Daily improvement drip: fill missing facts from stored documents, capped.

Owner decision 2026-12-23 (plan §7 Phase 1): instead of one bulk re-read, a
daily run reads the stored documents that were never asked for what the record
now needs, highest value first, within a daily budget
(``IMPROVE_DAILY_BUDGET_USD``, default $2). It reuses the existing readers and
storage paths; it adds no reader, prompt or rule.

Two kinds of work:

* ``price`` — a price list or availability map with no repaired reading for
  its current content (``backfill_price_sqm._is_already_read``). Read with the
  price reader and stored through the normal price/sqm path.
* ``facts`` — a brochure or technical spec whose stored reading predates the
  fact fields (no ``total_units`` key) or that was never read. Read with the
  current ``extract_info`` prompt (``sync._do_llm_extraction``), which asks
  every field at once: unit types, bedrooms, bathrooms, total units, sizes,
  amenities, delivery, developer, financing.

Ask once (rule 4.1): a document is asked once per content version. A stored
reading is the record; a document that answered nothing is recorded in the
ledger with its md5 and is not asked again until the file changes. Only a
provider failure is retried, on a later day, at most ``MAX_ATTEMPTS`` times.

Priority: listings linked to a site first, then everything else; within that,
the newest price list of each development, then brochures/specs, then older
price lists. Developments whose documents changed most recently come first, so
a document the scanner just detected moves its development's gaps forward.
"""
from __future__ import annotations

import fcntl
import json
import logging
import os
import time
from contextlib import contextmanager
from datetime import datetime, timezone
from pathlib import Path

from mcp_server import config, db, extractor

log = logging.getLogger("improve_drip")

DAILY_BUDGET_USD = float(os.environ.get("IMPROVE_DAILY_BUDGET_USD", "2"))
MAX_ATTEMPTS = 3
MAX_CONSECUTIVE_PROVIDER_FAILURES = 5
# Planning estimates, from logged averages; the budget check uses real spend.
EST_COST = {"price": 0.015, "facts": 0.002}
PRICE_TYPES = ("price_list", "availability_map")
FACT_TYPES = ("brochure", "technical_specs")
CALL_DELAY = float(os.environ.get("IMPROVE_CALL_DELAY", "0.5"))

STATE_DIR = Path(os.environ.get(
    "IMPROVE_STATE_DIR", str(Path(config.__file__).resolve().parent.parent
                              / "data" / "improve")))
LOCK_PATH = Path(os.environ.get("IMPROVE_LOCK", "/tmp/improve-drip.lock"))
PRICE_REREAD_LOCK = Path(os.environ.get("PRICE_REREAD_LOCK", "/tmp/price-reread.lock"))

TIER_LABELS = {
    0: "linked: newest price list",
    1: "linked: brochure/specs",
    2: "linked: older price list",
    3: "unlinked: newest price list",
    4: "unlinked: brochure/specs",
    5: "unlinked: older price list",
}


# ── Ledger (ask-once record for documents that answered nothing) ─────────────

def _ledger_path() -> Path:
    return STATE_DIR / "ledger.json"


def load_ledger() -> dict:
    path = _ledger_path()
    if not path.exists():
        return {}
    try:
        return json.loads(path.read_text(encoding="utf-8"))
    except (OSError, ValueError):
        log.warning("improve ledger unreadable; starting empty")
        return {}


def save_ledger(ledger: dict) -> None:
    STATE_DIR.mkdir(parents=True, exist_ok=True)
    tmp = _ledger_path().with_suffix(".tmp")
    tmp.write_text(json.dumps(ledger, indent=1, sort_keys=True), encoding="utf-8")
    tmp.replace(_ledger_path())


def _key(kind: str, doc: dict) -> str:
    return f"{kind}|{doc['dev_slug']}|{doc['drive_file_id']}"


def _ledger_blocks(ledger: dict, kind: str, doc: dict) -> bool:
    """True when this content version was already asked (or gave up)."""
    entry = ledger.get(_key(kind, doc))
    if not entry or entry.get("md5") != doc.get("md5"):
        return False
    if entry.get("outcome") == "provider_failure":
        return int(entry.get("attempts") or 0) >= MAX_ATTEMPTS
    return True


def _record(ledger: dict, kind: str, doc: dict, outcome: str, cost: float,
            day: str) -> None:
    key = _key(kind, doc)
    previous = ledger.get(key) or {}
    same = previous.get("md5") == doc.get("md5")
    ledger[key] = {
        "md5": doc.get("md5"),
        "outcome": outcome,
        "attempts": (int(previous.get("attempts") or 0) if same else 0) + 1,
        "day": day,
        "cost": round(float(cost), 6),
    }


# ── Selection ────────────────────────────────────────────────────────────────

def _price_runner():
    import importlib.util
    path = Path(__file__).resolve().parent.parent / "scripts" / "backfill_price_sqm.py"
    spec = importlib.util.spec_from_file_location("_improve_backfill_price_sqm", path)
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


def _candidate_docs(conn) -> list[dict]:
    types = PRICE_TYPES + FACT_TYPES
    marks = ", ".join("?" for _ in types)
    rows = conn.execute(
        f"""SELECT d.*, COALESCE(d.doc_type_override, d.doc_type) AS kind_type,
                   dev.name AS dev_name, dev.zone AS dev_zone,
                   dev.location AS dev_location,
                   COALESCE(d.modified_time, d.created_at, '') AS doc_date
              FROM documents d
              JOIN developments dev ON dev.slug = d.dev_slug
             WHERE COALESCE(dev.lifecycle_state, 'active') = 'active'
               AND COALESCE(d.publicly_shareable, 1) = 1
               AND COALESCE(d.relevance, '') != 'mismatch'
               AND COALESCE(d.doc_type_override, d.doc_type) IN ({marks})""",
        types,
    ).fetchall()
    return [dict(row) for row in rows]


def _linked_slugs(conn) -> set[str]:
    try:
        rows = conn.execute(
            "SELECT DISTINCT dev_slug FROM wix_links WHERE link_state = 'linked'"
        ).fetchall()
    except Exception:
        return set()
    return {row[0] for row in rows}


def _facts_asked(conn, doc: dict) -> bool:
    row = conn.execute(
        """SELECT json_type(data, '$.total_units') IS NOT NULL
             FROM extracted WHERE dev_slug = ? AND drive_file_id = ?""",
        (doc["dev_slug"], doc["drive_file_id"]),
    ).fetchone()
    return bool(row and row[0])


def _readable(doc: dict) -> bool:
    # "._name" files are macOS AppleDouble metadata copied beside a real file
    # into Drive; they hold no document.
    if Path(str(doc.get("drive_name") or doc.get("local_path") or "")).name.startswith("._"):
        return False
    for key in ("text_path", "local_path"):
        value = doc.get(key)
        if value and Path(value).exists():
            return True
    return False


def build_queue(conn=None, ledger: dict | None = None, runner=None) -> list[dict]:
    """Every document still to ask, in priority order. No model calls."""
    conn = conn or db.get_conn()
    ledger = load_ledger() if ledger is None else ledger
    runner = runner or _price_runner()
    linked = _linked_slugs(conn)
    docs = _candidate_docs(conn)

    newest_price: dict[str, str] = {}
    dev_activity: dict[str, str] = {}
    for doc in docs:
        slug = doc["dev_slug"]
        dev_activity[slug] = max(dev_activity.get(slug, ""), doc["doc_date"] or "")
        if doc["kind_type"] in PRICE_TYPES:
            current = newest_price.get(slug)
            if current is None or (doc["doc_date"], doc["drive_file_id"]) > current:
                newest_price[slug] = (doc["doc_date"], doc["drive_file_id"])

    queue = []
    for doc in docs:
        if not _readable(doc):
            continue
        slug = doc["dev_slug"]
        if doc["kind_type"] in PRICE_TYPES:
            kind = "price"
            if _ledger_blocks(ledger, kind, doc) or runner._is_already_read(doc, "text", False):
                continue
            newest = newest_price.get(slug) == (doc["doc_date"], doc["drive_file_id"])
            tier = 0 if newest else 2
        else:
            kind = "facts"
            if _ledger_blocks(ledger, kind, doc) or _facts_asked(conn, doc):
                continue
            tier = 1
        if slug not in linked:
            tier += 3
        entry = ledger.get(_key(kind, doc)) or {}
        queue.append({"tier": tier, "kind": kind, "doc": doc,
                      "activity": dev_activity.get(slug, ""),
                      "retry": entry.get("outcome") == "provider_failure"})

    # Tier first; then the most recently active development; then newest doc.
    # A document whose last ask failed waits behind every fresh one, so a
    # document the providers reject (too large, malformed) cannot stall a run.
    queue.sort(key=lambda item: (item["doc"]["doc_date"] or ""), reverse=True)
    queue.sort(key=lambda item: item["activity"], reverse=True)
    queue.sort(key=lambda item: (item["retry"], item["tier"]))
    return queue


def summarize_queue(queue: list[dict]) -> dict:
    out: dict[str, dict] = {}
    for item in queue:
        label = TIER_LABELS[item["tier"]]
        entry = out.setdefault(label, {"documents": 0, "developments": set(),
                                       "est_cost": 0.0})
        entry["documents"] += 1
        entry["developments"].add(item["doc"]["dev_slug"])
        entry["est_cost"] += EST_COST[item["kind"]]
    return {label: {"documents": v["documents"],
                    "developments": len(v["developments"]),
                    "est_cost": round(v["est_cost"], 2)}
            for label, v in sorted(out.items(), key=lambda kv: min(
                t for t, l in TIER_LABELS.items() if l == kv[0]))}


# ── Run ──────────────────────────────────────────────────────────────────────

def _process_spend() -> float:
    """This process's own logged model spend (``llm_chain.process_spend``).

    Never the table total: the scanner, drip_vision and a backfill log calls
    at the same time, and their spend is not this run's.
    """
    from mcp_server import llm_chain
    return llm_chain.process_spend()


def spent_today(ledger: dict, day: str) -> float:
    return round(sum(float(e.get("cost") or 0.0) for e in ledger.values()
                     if e.get("day") == day), 6)


def _read_price(runner, doc: dict) -> str:
    result = runner.read_document(doc, "text")
    if not result:
        return "no_result"
    from mcp_server import price_sqm
    if price_sqm.UNITS_TRUNCATED_MARKER in (result.get("notes") or ""):
        return "provider_failure"
    dev = {"slug": doc["dev_slug"], "name": doc.get("dev_name") or doc["dev_slug"],
           "zone": doc.get("dev_zone"), "location": doc.get("dev_location")}
    runner._store_result(dev, doc, result, "text")
    has_prices = price_sqm._has_any_value(result.get("price_per_sqm") or {})
    return "stored" if has_prices else "stored_no_prices"


def _read_facts(doc: dict) -> str:
    from mcp_server import sync
    dev = db.get_development(doc["dev_slug"]) or {
        "slug": doc["dev_slug"], "name": doc.get("dev_name")}
    result = sync._do_llm_extraction(dev, doc)
    if result is None:
        # _do_llm_extraction swallows ProviderUnavailable and returns None; the
        # file is readable (checked when queued), so treat it as retryable.
        return "provider_failure"
    return "stored"


@contextmanager
def _lock():
    """Hold the improvement lock and the price re-read lock.

    ``backfill_price_sqm.py`` runs under ``flock /tmp/price-reread.lock``; the
    two must never read the same documents at the same time.
    """
    handles = []
    try:
        for path in (LOCK_PATH, PRICE_REREAD_LOCK):
            path.parent.mkdir(parents=True, exist_ok=True)
            handle = open(path, "a")
            try:
                fcntl.flock(handle, fcntl.LOCK_EX | fcntl.LOCK_NB)
            except BlockingIOError:
                handle.close()
                raise RuntimeError(f"another run holds {path}")
            handles.append(handle)
        yield
    finally:
        for handle in handles:
            fcntl.flock(handle, fcntl.LOCK_UN)
            handle.close()


def run(*, budget: float | None = None, dry_run: bool = False,
        limit: int | None = None, today: str | None = None) -> dict:
    """Read queued documents in priority order until the day's budget is used."""
    budget = DAILY_BUDGET_USD if budget is None else float(budget)
    day = today or datetime.now(timezone.utc).date().isoformat()
    with _lock():
        ledger = load_ledger()
        runner = _price_runner()
        runner.CALL_DELAY = 0
        queue = build_queue(ledger=ledger, runner=runner)
        already = spent_today(ledger, day)
        report = {
            "day": day, "budget": budget, "spent_before": already,
            "backlog": summarize_queue(queue), "dry_run": dry_run,
            "items": [], "stopped": None,
        }
        if dry_run:
            projected, plan = already, []
            for item in queue:
                if projected + EST_COST[item["kind"]] > budget:
                    break
                projected += EST_COST[item["kind"]]
                plan.append(item)
            report["would_read"] = summarize_queue(plan)
            report["would_spend"] = round(projected - already, 2)
            report["slugs_first"] = sorted({i["doc"]["dev_slug"] for i in plan})[:50]
            return report

        failures = 0
        for item in queue:
            if limit is not None and len(report["items"]) >= limit:
                report["stopped"] = "limit"
                break
            spent = spent_today(ledger, day)
            if spent + EST_COST[item["kind"]] > budget:
                report["stopped"] = "budget"
                break
            doc, kind = item["doc"], item["kind"]
            started = _process_spend()
            try:
                outcome = _read_price(runner, doc) if kind == "price" else _read_facts(doc)
            except extractor.ProviderUnavailable as exc:
                log.warning("[%s] %s provider unavailable: %s",
                            doc["dev_slug"], doc["drive_file_id"], exc)
                outcome = "provider_failure"
            except Exception as exc:  # recorded, never retried blindly
                log.exception("[%s] %s read failed", doc["dev_slug"], doc["drive_file_id"])
                outcome = f"error: {type(exc).__name__}"
            cost = max(0.0, _process_spend() - started)
            _record(ledger, kind, doc, outcome, cost, day)
            save_ledger(ledger)
            report["items"].append({
                "slug": doc["dev_slug"], "file": doc.get("drive_name"),
                "drive_file_id": doc["drive_file_id"], "kind": kind,
                "tier": item["tier"], "outcome": outcome, "cost": round(cost, 5),
            })
            log.info("[%s] %s %s -> %s ($%.4f)", doc["dev_slug"], kind,
                     doc.get("drive_name"), outcome, cost)
            if outcome == "provider_failure":
                failures += 1
                if failures >= MAX_CONSECUTIVE_PROVIDER_FAILURES:
                    report["stopped"] = "providers"
                    break
            else:
                failures = 0
            time.sleep(CALL_DELAY)
        else:
            report["stopped"] = report["stopped"] or "queue_empty"

        report["spent"] = round(spent_today(ledger, day) - already, 4)
        report["remaining"] = summarize_queue(
            build_queue(ledger=ledger, runner=runner))
        write_report(report)
        return report


def write_report(report: dict) -> Path:
    out_dir = STATE_DIR / "reports"
    out_dir.mkdir(parents=True, exist_ok=True)
    stamp = datetime.now(timezone.utc).strftime("%Y%m%dT%H%M%SZ")
    path = out_dir / f"{report['day']}-{stamp}.json"
    path.write_text(json.dumps(report, indent=1, default=str), encoding="utf-8")
    outcomes: dict[str, int] = {}
    for item in report["items"]:
        outcomes[item["outcome"]] = outcomes.get(item["outcome"], 0) + 1
    lines = [f"# Improvement drip {report['day']}", "",
             f"Budget ${report['budget']:.2f}; spent ${report.get('spent', 0):.4f}; "
             f"stopped: {report['stopped']}", "",
             "Outcomes: " + ", ".join(f"{k} {v}" for k, v in sorted(outcomes.items())),
             "", "| Remaining | Documents | Developments | Est. cost |",
             "| --- | ---: | ---: | ---: |"]
    for label, entry in (report.get("remaining") or {}).items():
        lines.append(f"| {label} | {entry['documents']} | {entry['developments']} "
                     f"| ${entry['est_cost']:.2f} |")
    path.with_suffix(".md").write_text("\n".join(lines) + "\n", encoding="utf-8")
    return path


__all__ = ["DAILY_BUDGET_USD", "build_queue", "run", "summarize_queue"]
