# -*- coding: utf-8 -*-
"""Daily per-site drip: select candidates, dry-run, optionally send, report."""
from __future__ import annotations

import json
from datetime import date, datetime, timezone
from pathlib import Path

from . import atlas_media, config, db, drip_evidence, drip_preview, ingestion_client

DEFAULT_LIMITS = {"recovery": 5, "change": 3, "new": 2}
CLASSES = ("recovery", "change", "new")
_RECOVERY_NOTE = (
    "RevisionLedger records revision, semantic hash, kind and timestamp but no "
    "delivery/receipt status, so the recovery class is empty."
)


def _day(today):
    if today is None:
        return datetime.now(timezone.utc).date()
    if isinstance(today, datetime):
        return today.date()
    if isinstance(today, date):
        return today
    return date.fromisoformat(str(today)[:10])


def _stamp():
    return datetime.now(timezone.utc).replace(microsecond=0).isoformat().replace(
        "+00:00", "Z")


def _row_dict(row):
    if isinstance(row, dict):
        return row
    try:
        return dict(row)
    except Exception:
        return {}


def _is_rental(row):
    try:
        from . import wix_content
        return wix_content.is_rental_listing(row)
    except Exception:
        values = {str(row.get(key) or "").strip().casefold()
                  for key in ("listing_type", "status")}
        return bool(values & {"rental", "rent", "for rent",
                              "long term rental", "short term rental"})


def _media_rank(conn, slug):
    """Local media/cover rank for deterministic new-candidate ordering."""
    rows, _gaps = drip_evidence.manifest_rows(conn, slug)
    manifest = atlas_media.build_media(rows)
    media = manifest.get("media") or []
    updates = manifest.get("constructionUpdates") or []
    return len(media) + len(updates), manifest.get("cover_index") is not None


def _completeness_reasons(item):
    reasons = []
    copy = item.get("copy") if isinstance(item.get("copy"), dict) else {}
    for locale in ("en", "es"):
        block = copy.get(locale) if isinstance(copy.get(locale), dict) else {}
        for field in ("summary", "brief"):
            value = block.get(field)
            if not isinstance(value, str) or not value.strip():
                reasons.append(f"copy.{locale}.{field} is null")
    if item.get("coverIndex") is None:
        reasons.append("coverIndex is null")
    if not item.get("media"):
        reasons.append("media is empty")
    facts = item.get("facts") if isinstance(item.get("facts"), dict) else {}
    if not facts.get("townSlug"):
        reasons.append("facts.townSlug is null")
    return reasons


def _item_clean(item, result):
    if not isinstance(result, dict):
        return False
    media = list(item.get("media") or []) + list(item.get("constructionUpdates") or [])
    decisions = result.get("media")
    if not isinstance(decisions, list):
        decisions = []
    return (
        result.get("externalId") == item.get("externalId")
        and result.get("outcome") == "accepted"
        and ingestion_client.warnings_acceptable(result.get("warnings"))
        and not result.get("reason")
        and result.get("wouldWriteRevision") == item.get("revision")
        and len(decisions) == len(media)
        and all(isinstance(entry, dict)
                and entry.get("outcome") == "accepted"
                and not entry.get("reason")
                for entry in decisions)
    )


def _unclean_reason(item, result):
    if not isinstance(result, dict):
        return "missing_receipt"
    parts = []
    if result.get("outcome") != "accepted":
        parts.append(f"outcome={result.get('outcome')!r}")
    warnings = result.get("warnings") or []
    if not isinstance(warnings, list):
        warnings = [warnings]
    for warning in warnings:
        parts.append(f"warning: {warning}")
    if result.get("reason"):
        parts.append(f"reason: {result['reason']}")
    if result.get("wouldWriteRevision") != item.get("revision"):
        parts.append(
            f"wouldWriteRevision={result.get('wouldWriteRevision')!r} "
            f"!= revision {item.get('revision')!r}")
    decisions = result.get("media")
    if not isinstance(decisions, list):
        decisions = []
    media = list(item.get("media") or []) + list(item.get("constructionUpdates") or [])
    for decision in decisions:
        if isinstance(decision, dict) and (
                decision.get("outcome") != "accepted" or decision.get("reason")):
            sha = str(decision.get("sha256") or "?")[:12]
            parts.append(
                f"media {sha} {decision.get('outcome')}: {decision.get('reason')}")
    if len(decisions) != len(media):
        parts.append(f"media decisions {len(decisions)} != media {len(media)}")
    return "; ".join(parts) or "unclean_receipt"


def _receipt_items(receipt):
    items = receipt.get("items") if isinstance(receipt, dict) else None
    by_id = {}
    ordered = []
    if isinstance(items, list):
        for entry in items:
            if not isinstance(entry, dict):
                continue
            ordered.append(entry)
            if entry.get("externalId") is not None:
                by_id[entry.get("externalId")] = entry
    return by_id, ordered


def _site_text_usage(conn, day):
    try:
        row = conn.execute(
            """SELECT count(*), coalesce(sum(list_cost), 0)
                 FROM model_calls
                WHERE purpose='site_text' AND substr(called_at, 1, 10)=?""",
            (day.isoformat(),),
        ).fetchone()
        count, cost = row[0], row[1]
    except Exception:
        count, cost = 0, 0
    return {"purpose": "site_text", "date": day.isoformat(),
            "model_calls": int(count or 0), "list_cost": float(cost or 0.0)}


def _render_markdown(report):
    counts = report["counts"]
    lines = [
        f"# Drip report — {report['site_id']} — {report['date']}",
        "",
        f"- mode: {'live' if report['live'] else 'dry-run only'}",
        f"- generated at: {report['generated_at']}",
        "- limits: " + ", ".join(
            f"{key}={report['limits'].get(key)}" for key in CLASSES),
        f"- receipt body hash: {report.get('receipt_body_hash')}",
    ]
    if report.get("live_receipt_body_hash") is not None:
        lines.append(
            f"- live receipt body hash: {report['live_receipt_body_hash']}")
    lines += [
        f"- write_text: {report.get('write_text')}",
        "",
        "## Counts",
        "",
        "| class | candidates | selected | held | clean | sent |",
        "| --- | ---: | ---: | ---: | ---: | ---: |",
    ]
    for key in CLASSES + ("total",):
        row = counts.get(key) or {}
        lines.append(
            f"| {key} | {row.get('candidates', 0)} | {row.get('selected', 0)} "
            f"| {row.get('held', 0)} | {row.get('clean', 0)} "
            f"| {row.get('sent', 0)} |")
    lines += [
        "",
        "## Items",
        "",
        "| slug | class | revision | outcome | warnings | held reason | missing reasons |",
        "| --- | --- | ---: | --- | --- | --- | --- |",
    ]
    for item in report.get("items") or []:
        warnings = "; ".join(str(w) for w in (item.get("warnings") or [])) or "—"
        held = item.get("held_reason") or "—"
        missing = item.get("missing_reasons") or []
        missing_text = "; ".join(
            f"{m.get('field')}: {m.get('reason')}" if isinstance(m, dict) else str(m)
            for m in missing) or "—"
        def esc(value):
            return str(value).replace("|", "\\|").replace("\n", " ")
        lines.append(
            f"| {esc(item.get('slug'))} | {esc(item.get('class'))} "
            f"| {item.get('revision')} | {esc(item.get('outcome'))} "
            f"| {esc(warnings)} | {esc(held)} | {esc(missing_text)} |")
    if not report.get("items"):
        lines.append("| — | — | — | — | — | — | — |")
    usage = report.get("site_text") or {}
    lines += [
        "",
        "## Site text",
        "",
        f"- purpose site_text calls today ({report['date']}): "
        f"{usage.get('model_calls', 0)}",
        f"- summed list_cost today: {usage.get('list_cost', 0.0)}",
        "",
        "## Notes",
        "",
        f"- {report.get('recovery_note')}",
        f"- new listings skipped, still held unchanged: {', '.join(report.get('skipped_held') or []) or 'none'}",
        "",
    ]
    return "\n".join(lines)


def _chunks(entries, stamp):
    """Pack entries, in order, into batches that pass the contract limits."""
    batches, current = [], []
    for entry in entries:
        trial = current + [entry]
        try:
            envelope = ingestion_client.build_batch_envelope(
                [e["item"] for e in trial], mode="replace", sent_at=stamp)
            ingestion_client.check_batch_limits(
                envelope, ingestion_client.canonical_bytes(envelope))
            current = trial
        except ingestion_client.BatchLimitError:
            if not current:
                raise
            batches.append(current)
            current = [entry]
    if current:
        batches.append(current)
    return batches


def _previously_held(site_id, day):
    """slug -> semantic hash of new items held in this site's earlier reports."""
    held = {}
    reports_dir = Path(config.DATA_DIR) / "reports"
    for path in sorted(reports_dir.glob(f"drip-{site_id}-*.json")):
        if path.stem.endswith(day.isoformat()):
            continue
        try:
            report = json.loads(path.read_text(encoding="utf-8"))
        except (OSError, ValueError):
            continue
        for entry in report.get("items") or []:
            if (entry.get("class") == "new" and entry.get("semantic_hash")
                    and str(entry.get("outcome") or "").startswith("held")):
                held[entry["slug"]] = entry["semantic_hash"]
    return held


def run(site_id, *, client, live=False, today=None, limits=DEFAULT_LIMITS,
        write_text=True):
    """Select candidates, dry-run in one batch, optionally send clean ones."""
    if not site_id:
        raise ValueError("site_id is required")
    ledger = getattr(client, "ledger", None)
    if ledger is None:
        raise ValueError("client.ledger is required")
    day = _day(today)
    stamp = _stamp()
    effective_limits = dict(DEFAULT_LIMITS)
    if limits:
        effective_limits.update(limits)
    conn = db.get_conn()

    # Active sale/presale developments only; rentals have their own workflow.
    rows = conn.execute(
        """SELECT slug, name, status, property_type
             FROM developments
            WHERE lifecycle_state='active'
            ORDER BY slug""",
    ).fetchall()
    active = []
    for raw in rows:
        row = _row_dict(raw)
        slug = row.get("slug")
        if not slug or _is_rental(row):
            continue
        active.append(slug)

    new_slugs = []
    change_candidates = []
    recovery_candidates = []
    preview_cache = {}

    for slug in active:
        current = ledger.current(slug)
        if current is None:
            new_slugs.append(slug)
            continue
        try:
            result = drip_preview.preview(
                slug, ledger=ledger, site_id=site_id, write_text=write_text)
        except ValueError as exc:
            if str(exc) == "rental_listing":
                continue
            raise
        if result.get("changed") is True:
            preview_cache[slug] = result
            change_candidates.append((current, slug))

    # Deterministic order within each class.
    change_candidates.sort(key=lambda pair: (
        pair[0].get("revision") or 0,
        pair[0].get("recorded_at") or "",
        pair[1],
    ))
    ranked_new = []
    for slug in new_slugs:
        media_count, has_cover = _media_rank(conn, slug)
        ranked_new.append((-media_count, 0 if has_cover else 1, slug))
    ranked_new.sort()
    ranked_new_slugs = [entry[2] for entry in ranked_new]

    selected = []
    delta_change = max(0, int(effective_limits.get("change", 0)))
    delta_new = max(0, int(effective_limits.get("new", 0)))
    delta_recovery = max(0, int(effective_limits.get("recovery", 0)))

    for current, slug in change_candidates[:delta_change]:
        result = preview_cache[slug]
        selected.append({"class": "change", "slug": slug, "result": result})
    # A new listing held on an earlier day keeps being held until its item
    # changes, so it is skipped then instead of taking a slot every day. Its
    # text is already frozen, so checking it again costs no model call.
    previously_held = _previously_held(site_id, day)
    skipped_held = []
    for slug in ranked_new_slugs:
        if len([e for e in selected if e["class"] == "new"]) >= delta_new:
            break
        result = drip_preview.preview(
            slug, ledger=ledger, site_id=site_id, write_text=write_text)
        item = (result or {}).get("item")
        if (slug in previously_held and isinstance(item, dict)
                and previously_held[slug] == ingestion_client.semantic_item_hash(item)):
            skipped_held.append(slug)
            continue
        selected.append({"class": "new", "slug": slug, "result": result})
    # Recovery is empty because the ledger has no delivery status; keep the
    # explicit cap loop so the count is visible in the report.
    for current, slug in recovery_candidates[:delta_recovery]:
        result = preview_cache[slug]
        selected.append({"class": "recovery", "slug": slug, "result": result})

    counts = {
        cls: {"candidates": 0, "selected": 0, "held": 0, "clean": 0, "sent": 0}
        for cls in CLASSES
    }
    counts["recovery"]["candidates"] = len(recovery_candidates)
    counts["change"]["candidates"] = len(change_candidates)
    counts["new"]["candidates"] = len(new_slugs)

    report_items = []
    dry_run_entries = []
    for selected_entry in selected:
        cls = selected_entry["class"]
        slug = selected_entry["slug"]
        result = selected_entry["result"] or {}
        item = result.get("item") if isinstance(result.get("item"), dict) else {}
        revision = item.get("revision")
        missing_reasons = list(result.get("missing_reasons") or [])
        entry = {
            "slug": slug,
            "class": cls,
            "revision": revision,
            "outcome": None,
            "dry_run_outcome": None,
            "warnings": [],
            "held_reason": None,
            "missing_reasons": missing_reasons,
            "item": item,
        }
        counts[cls]["selected"] += 1
        reasons = _completeness_reasons(item)
        if reasons:
            entry["outcome"] = "held_incomplete"
            entry["held_reason"] = "; ".join(reasons)
            report_items.append(entry)
        else:
            dry_run_entries.append(entry)
            # Provisional; updated after the batch dry run.
            report_items.append(entry)

    # The contract caps a batch (items, media references, bytes), so entries
    # are packed into as few batches as fit; each batch is dry-run, and on a
    # live run re-dry-run and sent, on its own.
    receipts = []
    for chunk in _chunks(dry_run_entries, stamp):
        chunk_receipt = client.dry_run(
            [entry["item"] for entry in chunk], mode="replace", sent_at=stamp)
        receipts.append(chunk_receipt)
        by_id, ordered = _receipt_items(chunk_receipt)
        for index, entry in enumerate(chunk):
            item = entry["item"]
            item_receipt = by_id.get(item.get("externalId"))
            if item_receipt is None and index < len(ordered):
                item_receipt = ordered[index]
            entry["dry_run_outcome"] = (
                item_receipt.get("outcome") if isinstance(item_receipt, dict)
                else None)
            warnings = (item_receipt.get("warnings")
                        if isinstance(item_receipt, dict) else None)
            entry["warnings"] = warnings if isinstance(warnings, list) else []
            if isinstance(item_receipt, dict) and item_receipt.get("reason"):
                entry["receipt_reason"] = item_receipt.get("reason")
            if _item_clean(item, item_receipt):
                entry["outcome"] = "clean"
            else:
                entry["outcome"] = "held_unclean"
                entry["held_reason"] = _unclean_reason(item, item_receipt)
    receipt = receipts[0] if receipts else None

    clean_entries = [entry for entry in dry_run_entries
                     if entry["outcome"] == "clean"]
    live_receipts = []
    sent_entries = []
    if live and clean_entries:
        for chunk in _chunks(clean_entries, stamp):
            clean_items = [entry["item"] for entry in chunk]
            chunk_receipt = client.dry_run(
                clean_items, mode="replace", sent_at=stamp)
            live_receipts.append(chunk_receipt)
            client.submit_reviewed_replace(
                clean_items, sent_at=stamp, receipt=chunk_receipt)
            for item in clean_items:
                ledger.record_item(item)
            if hasattr(ledger, "conn") and ledger.conn is not None:
                try:
                    ledger.conn.commit()
                except Exception:
                    pass
            for entry in chunk:
                entry["outcome"] = "sent"
                sent_entries.append(entry)
    live_receipt = live_receipts[0] if live_receipts else None

    for entry in report_items:
        outcome = entry.get("outcome")
        cls = entry["class"]
        if outcome in {"held_incomplete", "held_unclean"}:
            counts[cls]["held"] += 1
        elif outcome == "sent":
            counts[cls]["clean"] += 1
            counts[cls]["sent"] += 1
        elif outcome == "clean":
            counts[cls]["clean"] += 1
    total = {"candidates": 0, "selected": 0, "held": 0, "clean": 0, "sent": 0}
    for cls in CLASSES:
        for key in total:
            total[key] += counts[cls][key]
    counts["total"] = total

    public_items = []
    for entry in report_items:
        public_items.append({
            "slug": entry["slug"],
            "class": entry["class"],
            "semantic_hash": (ingestion_client.semantic_item_hash(entry["item"])
                              if entry.get("item") else None),
            "revision": entry["revision"],
            "outcome": entry["outcome"],
            "dry_run_outcome": entry.get("dry_run_outcome"),
            "warnings": entry.get("warnings") or [],
            "held_reason": entry.get("held_reason"),
            "missing_reasons": entry.get("missing_reasons") or [],
        })

    usage = _site_text_usage(conn, day)
    report = {
        "site_id": site_id,
        "date": day.isoformat(),
        "generated_at": _stamp(),
        "live": bool(live),
        "write_text": bool(write_text),
        "limits": effective_limits,
        "recovery_note": _RECOVERY_NOTE,
        "skipped_held": skipped_held,
        "counts": counts,
        "items": public_items,
        "site_text": usage,
        "receipt_body_hash": (receipt.get("bodyHash")
                              if isinstance(receipt, dict) else None),
        "live_receipt_body_hash": (live_receipt.get("bodyHash")
                                   if isinstance(live_receipt, dict) else None),
        "receipt_body_hashes": [r.get("bodyHash") for r in receipts if isinstance(r, dict)],
        "live_receipt_body_hashes": [r.get("bodyHash") for r in live_receipts
                                     if isinstance(r, dict)],
    }

    reports_dir = Path(config.DATA_DIR) / "reports"
    reports_dir.mkdir(parents=True, exist_ok=True)
    json_path = reports_dir / f"drip-{site_id}-{day.isoformat()}.json"
    md_path = reports_dir / f"drip-{site_id}-{day.isoformat()}.md"
    json_path.write_text(
        json.dumps(report, indent=2, ensure_ascii=False, default=str) + "\n",
        encoding="utf-8")
    md_path.write_text(_render_markdown(report), encoding="utf-8")
    report["report_paths"] = {"json": str(json_path), "md": str(md_path)}
    return report


__all__ = ["DEFAULT_LIMITS", "CLASSES", "run"]
