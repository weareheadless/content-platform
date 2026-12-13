#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""Freeze and re-read the release benchmark population by revision identity.

Today's candidates are rebuilt on every run, so a benchmark measured over "the
latest revisions" silently changes when the catalogue moves. This tool records
the population as immutable identities instead:

* ``--freeze OUT.json`` reads ``publication_revisions`` (target ``mcp``, status
  ``succeeded``), keeps the latest revision per ``dev_slug``, and writes for
  each entry the revision id, the SHA-256 of the stored payload, the review
  decision and omitted fields, the creation time, and the revision's
  ``publication_deliveries`` rows. The five failed 2026-12-13 publications are
  recorded as negative controls with the blocking reason actually stored in the
  database, or ``absent`` when storage has no such record. Nothing is invented.
* ``--verify IN.json`` re-reads the catalogue and reports ``same`` / ``moved``
  (revision id or payload hash differs) / ``missing`` (the slug no longer has a
  succeeded MCP revision), plus a summary line.

Both modes read through a ``file:...?mode=ro&immutable=1`` SQLite URI, so they
cannot write to the catalogue. ``immutable=1`` deliberately ignores a non-empty
``-wal`` file; the tool warns when one exists because the read then reflects the
last checkpoint rather than the newest committed frames. Run a passive
checkpoint (or point at a quiescent copy) if that matters.

The frozen file is deterministic: sorted keys and rows, no "now" timestamp, so
re-running ``--freeze`` over unchanged storage produces byte-identical output.
No report file is written inside the repository unless ``--freeze`` is given an
explicit path.

Usage (from ``mcp/``)::

    PYTHONPATH=. python scripts/freeze_release_population.py --freeze /tmp/pop.json
    PYTHONPATH=. python scripts/freeze_release_population.py --verify /tmp/pop.json

``--verify`` exits 0 when every entry and control is unchanged and 1 on drift.
``--db`` overrides the catalogue path for fixtures; production uses
``mcp_server.config.CATALOG_DB``.
"""
from __future__ import annotations

import argparse
import hashlib
import json
import sqlite3
import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

from mcp_server import config  # noqa: E402

SCHEMA = "release-population/1"

# The five failed publications named in the implementation contract. They are
# controls, not expected passes: a later run must still see the recorded block.
NEGATIVE_CONTROLS = ("baay", "costa-celeste", "nativo-sunset", "polo-5ta", "studio34")

# Publication-path jobs whose failure is a recorded block. Wix/consumer sync
# failures are excluded: they are delivery defects, not review/publication
# outcomes, and would mislabel an otherwise approved listing.
_FAILED_JOB_TYPES = ("publish_listing", "listing_review", "auto_update_listing")
_FAILED_JOB_STATES = ("failed", "review_required")
_APPROVALS = ("approve", "approve_with_omissions")

_LATEST_SQL = """
    SELECT r.* FROM publication_revisions r
     WHERE r.target='mcp' AND r.status='succeeded'
       AND r.id = (
             SELECT r2.id FROM publication_revisions r2
              WHERE r2.dev_slug=r.dev_slug AND r2.target='mcp'
                AND r2.status='succeeded'
              ORDER BY r2.created_at DESC, r2.id DESC LIMIT 1)
     ORDER BY r.dev_slug
"""


def catalog_path(explicit: str | None = None) -> Path:
    """Resolve the catalogue path from config (or an explicit test override)."""
    return Path(explicit) if explicit else Path(config.CATALOG_DB)


def open_readonly(path: Path) -> sqlite3.Connection:
    """Open the catalogue through an immutable, read-only SQLite URI."""
    if not path.exists():
        raise SystemExit(f"catalog not found: {path}")
    conn = sqlite3.connect(f"file:{path}?mode=ro&immutable=1", uri=True)
    conn.row_factory = sqlite3.Row
    conn.execute("PRAGMA query_only=ON")
    tables = {
        row[0] for row in conn.execute(
            "SELECT name FROM sqlite_master WHERE type='table'")
    }
    if "publication_revisions" not in tables:
        conn.close()
        raise SystemExit(
            f"catalog at {path} has no publication_revisions table through an "
            "immutable read. If the catalogue uses WAL and its schema/revisions "
            "live in an uncheckpointed -wal file, checkpoint it first."
        )
    return conn


def _warn_wal(path: Path) -> str | None:
    wal = Path(str(path) + "-wal")
    try:
        if wal.exists() and wal.stat().st_size:
            return (
                f"warning: {wal.name} is non-empty; an immutable read ignores "
                "uncheckpointed frames. Checkpoint first for a current snapshot."
            )
    except OSError:
        pass
    return None


def _payload_sha256(payload_json: str | None) -> str:
    return hashlib.sha256((payload_json or "").encode("utf-8")).hexdigest()


def _omitted_fields(raw: str | None):
    if raw is None:
        return None
    try:
        value = json.loads(raw)
    except (TypeError, ValueError):
        return None
    if isinstance(value, list):
        return sorted(str(item) for item in value)
    return None


def _deliveries(conn: sqlite3.Connection, dev_slug: str, revision_id: int) -> list[dict]:
    rows = conn.execute(
        """SELECT target, state FROM publication_deliveries
            WHERE dev_slug=? AND revision_id=? ORDER BY target, state""",
        (dev_slug, revision_id),
    ).fetchall()
    return [{"target": row["target"], "state": row["state"]} for row in rows]


def _latest_revisions(conn: sqlite3.Connection) -> list[sqlite3.Row]:
    return conn.execute(_LATEST_SQL).fetchall()


def _negative_control(conn: sqlite3.Connection, slug: str) -> dict:
    """Describe the most recent block actually recorded for a control slug.

    Candidates are a failed publication-path job (its recorded error) and a
    non-approving listing review decision. The newest record wins, so an old
    incidental job failure cannot mask the review decision that blocked the
    December batch. If neither exists, the control is ``absent``; no outcome is
    made up from the contract's narrative.
    """
    placeholders = ",".join("?" for _ in _FAILED_JOB_TYPES)
    state_placeholders = ",".join("?" for _ in _FAILED_JOB_STATES)
    job = conn.execute(
        f"""SELECT id, job_type, status, error, created_at FROM pipeline_jobs
             WHERE dev_slug=? AND job_type IN ({placeholders})
               AND status IN ({state_placeholders})
             ORDER BY created_at DESC, id DESC LIMIT 1""",
        (slug, *_FAILED_JOB_TYPES, *_FAILED_JOB_STATES),
    ).fetchone()

    decision = conn.execute(
        """SELECT id, decision, created_at, payload_json
             FROM listing_review_decisions
            WHERE dev_slug=?
            ORDER BY created_at DESC, id DESC LIMIT 1""",
        (slug,),
    ).fetchone()

    candidates = []
    if job is not None and (job["error"] or "").strip():
        candidates.append((job["created_at"], job["id"], {
            "dev_slug": slug,
            "outcome": "blocked",
            "blocking_reason": job["error"].strip(),
            "evidence": {
                "kind": "pipeline_job",
                "id": job["id"],
                "job_type": job["job_type"],
                "status": job["status"],
                "created_at": job["created_at"],
            },
        }))
    if decision is not None and decision["decision"] not in _APPROVALS:
        try:
            payload = json.loads(decision["payload_json"] or "{}")
        except (TypeError, ValueError):
            payload = {}
        reason = str(payload.get("reason") or "").strip()
        if not reason:
            conflicts = payload.get("conflicts") or []
            reason = "; ".join(
                str(item.get("reason")).strip()
                for item in conflicts
                if isinstance(item, dict) and item.get("reason")
            )
        candidates.append((decision["created_at"], decision["id"], {
            "dev_slug": slug,
            "outcome": "blocked",
            "blocking_reason": reason or "listing review decision did not approve",
            "evidence": {
                "kind": "listing_review_decision",
                "id": decision["id"],
                "decision": decision["decision"],
                "created_at": decision["created_at"],
            },
        }))

    if candidates:
        return max(candidates, key=lambda item: (item[0], item[1]))[2]

    return {
        "dev_slug": slug,
        "outcome": "absent",
        "blocking_reason": (
            "no failed publication-path job and no non-approving listing review "
            "decision is recorded for this slug"
        ),
        "evidence": None,
    }


def _summarise(entries: list[dict], controls: list[dict]) -> dict:
    wix_states: dict[str, int] = {}
    atlas_states: dict[str, int] = {}
    wix_held = 0
    for entry in entries:
        for delivery in entry["deliveries"]:
            if delivery["target"] == "wix":
                wix_states[delivery["state"]] = wix_states.get(delivery["state"], 0) + 1
                if delivery["state"] == "held":
                    wix_held += 1
            elif delivery["target"] == "atlas":
                atlas_states[delivery["state"]] = (
                    atlas_states.get(delivery["state"], 0) + 1
                )
    found = sum(1 for control in controls if control["outcome"] != "absent")
    revisions = [entry["revision_id"] for entry in entries]
    return {
        "entries": len(entries),
        "revision_range": [min(revisions), max(revisions)] if revisions else [],
        "wix_held": wix_held,
        "wix_states": dict(sorted(wix_states.items())),
        "atlas_states": dict(sorted(atlas_states.items())),
        "negative_controls": {
            "found": found,
            "absent": len(controls) - found,
            "total": len(controls),
        },
    }


def build_frozen(conn: sqlite3.Connection, db_path: Path) -> dict:
    """Read the catalogue into the frozen population document (pure read)."""
    entries = []
    for row in _latest_revisions(conn):
        entries.append({
            "dev_slug": row["dev_slug"],
            "revision_id": int(row["id"]),
            "payload_sha256": _payload_sha256(row["payload_json"]),
            "review_decision": row["review_decision"],
            "review_omitted_fields": _omitted_fields(row["review_omitted_fields"]),
            "created_at": row["created_at"],
            "deliveries": _deliveries(conn, row["dev_slug"], int(row["id"])),
        })
    controls = [_negative_control(conn, slug) for slug in NEGATIVE_CONTROLS]
    return {
        "schema": SCHEMA,
        "catalog": db_path.name,
        "entries": entries,
        "negative_controls": controls,
        "summary": _summarise(entries, controls),
    }


def dumps_frozen(document: dict) -> str:
    """Stable serialisation: sorted keys/rows, no wall-clock fields."""
    return json.dumps(document, indent=2, sort_keys=True, ensure_ascii=False) + "\n"


def write_frozen(document: dict, out_path: Path) -> None:
    out_path.parent.mkdir(parents=True, exist_ok=True)
    out_path.write_text(dumps_frozen(document), encoding="utf-8")


def verify_population(conn: sqlite3.Connection, frozen: dict) -> dict:
    """Compare a frozen document with current storage (pure read)."""
    current = {
        row["dev_slug"]: row for row in _latest_revisions(conn)
    }
    same = moved = missing = 0
    changes = []
    current_held = 0
    for entry in frozen.get("entries") or []:
        slug = entry.get("dev_slug")
        row = current.get(slug)
        if row is None:
            missing += 1
            changes.append({
                "dev_slug": slug,
                "status": "missing",
                "frozen_revision_id": entry.get("revision_id"),
                "current_revision_id": None,
                "payload_changed": None,
            })
            continue
        revision_id = int(row["id"])
        payload_sha256 = _payload_sha256(row["payload_json"])
        payload_changed = payload_sha256 != entry.get("payload_sha256")
        if revision_id != entry.get("revision_id") or payload_changed:
            moved += 1
            changes.append({
                "dev_slug": slug,
                "status": "moved",
                "frozen_revision_id": entry.get("revision_id"),
                "current_revision_id": revision_id,
                "payload_changed": payload_changed,
            })
        else:
            same += 1
        for delivery in _deliveries(conn, slug, revision_id):
            if delivery["target"] == "wix" and delivery["state"] == "held":
                current_held += 1

    control_changes = []
    for frozen_control in frozen.get("negative_controls") or []:
        slug = frozen_control.get("dev_slug")
        now = _negative_control(conn, slug)
        if (
            now["outcome"] != frozen_control.get("outcome")
            or now["blocking_reason"] != frozen_control.get("blocking_reason")
            or now["evidence"] != frozen_control.get("evidence")
        ):
            control_changes.append({
                "dev_slug": slug,
                "frozen_outcome": frozen_control.get("outcome"),
                "current_outcome": now["outcome"],
                "current_blocking_reason": now["blocking_reason"],
            })

    frozen_held = int((frozen.get("summary") or {}).get("wix_held") or 0)
    return {
        "entries": len(frozen.get("entries") or []),
        "same": same,
        "moved": moved,
        "missing": missing,
        "changes": changes,
        "negative_controls": {
            "total": len(frozen.get("negative_controls") or []),
            "changed": control_changes,
        },
        "wix_held": {"frozen": frozen_held, "current": current_held},
        "ok": not changes and not control_changes,
    }


# ── presentation ───────────────────────────────────────────────────────────

def _short(text: str | None, width: int) -> str:
    text = (text or "").replace("\n", " ")
    return text if len(text) <= width else text[: width - 1] + "…"


def format_freeze(document: dict, out_path: Path, warning: str | None) -> str:
    summary = document["summary"]
    lines = [
        f"frozen release population -> {out_path}",
        f"catalog: {document['catalog']} (read-only, immutable=1)",
        f"entries: {summary['entries']} dev_slugs, latest mcp/succeeded revision "
        f"per slug, ids {summary['revision_range']}",
        f"deliveries: wix {summary['wix_states'] or '{}'} "
        f"(held={summary['wix_held']}), atlas {summary['atlas_states'] or '{}'}",
        f"negative controls: {summary['negative_controls']['found']}/"
        f"{summary['negative_controls']['total']} found, "
        f"{summary['negative_controls']['absent']} absent",
    ]
    for control in document["negative_controls"]:
        evidence = control.get("evidence") or {}
        where = ""
        if evidence:
            where = (
                f"{evidence.get('kind')}#{evidence.get('id')} "
                f"{evidence.get('created_at', '')[:19]}Z"
            )
        lines.append(
            f"  {control['dev_slug']:<15} {control['outcome']:<7} {where:<42} "
            f"{_short(control['blocking_reason'], 80)}"
        )
    limit = 10
    if document["entries"]:
        lines.append(
            f"{'slug':<24} {'rev':>5} {'payload':<12} {'decision':<20} "
            f"{'wix':<8} {'atlas':<8} created"
        )
        for entry in document["entries"][:limit]:
            states = {d["target"]: d["state"] for d in entry["deliveries"]}
            lines.append(
                f"{entry['dev_slug']:<24} {entry['revision_id']:>5} "
                f"{entry['payload_sha256'][:12]:<12} "
                f"{str(entry['review_decision'] or '-'):<20} "
                f"{states.get('wix', '-'):<8} {states.get('atlas', '-'):<8} "
                f"{entry['created_at'][:19]}Z"
            )
        if len(document["entries"]) > limit:
            lines.append(
                f"  ... {len(document['entries']) - limit} more entries in the "
                "frozen file"
            )
    if warning:
        lines.append(warning)
    return "\n".join(lines)


def format_verify(result: dict, in_path: Path, db_path: Path,
                  warning: str | None) -> str:
    lines = [
        f"verify release population: {in_path}",
        f"catalog: {db_path.name} (read-only, immutable=1)",
        f"entries: {result['entries']} same={result['same']} "
        f"moved={result['moved']} missing={result['missing']}",
    ]
    for change in result["changes"]:
        if change["status"] == "missing":
            detail = f"no succeeded mcp revision (was {change['frozen_revision_id']})"
        else:
            detail = (
                f"{change['frozen_revision_id']} -> {change['current_revision_id']}"
                + (", payload changed" if change["payload_changed"] else "")
            )
        lines.append(f"  {change['status']:<8} {change['dev_slug']:<24} {detail}")
    controls = result["negative_controls"]
    lines.append(
        f"negative controls: {controls['total'] - len(controls['changed'])}/"
        f"{controls['total']} same, {len(controls['changed'])} changed"
    )
    for change in controls["changed"]:
        lines.append(
            f"  changed {change['dev_slug']}: {change['frozen_outcome']} -> "
            f"{change['current_outcome']}"
        )
    held = result["wix_held"]
    lines.append(f"wix held obligations: frozen={held['frozen']} current={held['current']}")
    if warning:
        lines.append(warning)
    lines.append("OK: population unchanged" if result["ok"] else "DRIFT detected")
    return "\n".join(lines)


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    mode = parser.add_mutually_exclusive_group(required=True)
    mode.add_argument("--freeze", metavar="OUT.json",
                      help="write the frozen population document")
    mode.add_argument("--verify", metavar="IN.json",
                      help="re-read storage and compare with a frozen document")
    parser.add_argument("--db", default=None,
                        help="catalogue path (default: mcp_server.config.CATALOG_DB)")
    args = parser.parse_args(argv)

    path = catalog_path(args.db)
    warning = _warn_wal(path)
    conn = open_readonly(path)
    try:
        if args.freeze:
            out_path = Path(args.freeze)
            document = build_frozen(conn, path)
            write_frozen(document, out_path)
            print(format_freeze(document, out_path, warning))
            return 0
        in_path = Path(args.verify)
        frozen = json.loads(in_path.read_text(encoding="utf-8"))
        result = verify_population(conn, frozen)
        print(format_verify(result, in_path, path, warning))
        return 0 if result["ok"] else 1
    finally:
        conn.close()


if __name__ == "__main__":
    raise SystemExit(main())
