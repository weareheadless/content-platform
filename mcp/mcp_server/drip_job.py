# -*- coding: utf-8 -*-
"""Daily per-site drip: select candidates, dry-run, optionally send, report."""
from __future__ import annotations

import html
import json
import logging
from datetime import date, datetime, timezone
from pathlib import Path

from . import atlas_media, config, db, drip_evidence, drip_preview, ingestion_client

log = logging.getLogger(__name__)

SUSI_SITE_ID = "susimacdonald"
SUSI_SNAPSHOT_PATH = "/home/admin/susimacdonald-headless/data/snapshot/Listings.json"
DEFAULT_LIMITS = {"recovery": 5, "change": 3, "new": 2}
# How long the Susi lane waits for a published row to appear on the live pages
# (the site caches its CMS read for minutes), and how often it looks.
SUSI_LIVE_WAIT_SECONDS = 900
SUSI_LIVE_POLL_SECONDS = 60
# A media origin or served-evidence failure holds that listing for the day and
# is reported; it never stops the batch.
PREVIEW_HOLD_REASONS = frozenset({
    "origin_unreachable", "url_unavailable", "source_page_unavailable",
    "served_hash_mismatch", "served_evidence_mismatch", "unexpected_origin",
})
CLASSES = ("recovery", "change", "new")
_RECOVERY_NOTE = (
    "Atlas: RevisionLedger records revision, semantic hash, kind and timestamp "
    "but no delivery/receipt status, so the recovery class is empty. Susi: "
    "recovery is a linked row still hidden (published: false), written and "
    "waiting to pass validation and be shown."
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


def _source_expired_slugs(conn):
    """Developments whose source stopped sharing (`freshness` expiry by source)."""
    expired = set()
    for sql in ("SELECT dev_slug FROM drive_scan_state WHERE source_health='unreachable'",
                "SELECT dev_slug FROM development_source_state WHERE state='stale'"):
        try:
            expired.update(str(row[0]) for row in conn.execute(sql).fetchall())
        except Exception:
            continue
    return expired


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


def _item_clean(item, result, missing_reasons=()):
    if not isinstance(result, dict):
        return False
    media = list(item.get("media") or []) + list(item.get("constructionUpdates") or [])
    decisions = result.get("media")
    if not isinstance(decisions, list):
        decisions = []
    return (
        result.get("externalId") == item.get("externalId")
        and result.get("outcome") == "accepted"
        and ingestion_client.warnings_acceptable(result.get("warnings"), missing_reasons)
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


def _item_confidence_level(item):
    facts = (item or {}).get("facts") if isinstance(item, dict) else None
    confidence = (facts or {}).get("confidence")
    return confidence.get("level") if isinstance(confidence, dict) else None


def _spend_today(conn, day):
    """All model spend recorded today, by purpose (re-reads, site text, …)."""
    try:
        rows = conn.execute(
            """SELECT coalesce(purpose, '?'), count(*), coalesce(sum(list_cost), 0)
                 FROM model_calls WHERE substr(called_at, 1, 10)=?
                GROUP BY 1 ORDER BY 3 DESC""",
            (day.isoformat(),),
        ).fetchall()
    except Exception:
        return {}
    return {str(r[0]): {"calls": int(r[1]), "list_cost": round(float(r[2]), 4)}
            for r in rows}


def summarize(report):
    """Step 8: what reached the site today, what was held and why, the
    confidence mix, how much of the catalogue is current, and the spend."""
    items = report.get("items") or []
    held_by_reason = {}
    for item in items:
        if str(item.get("outcome") or "").startswith("held"):
            reason = str(item.get("held_reason") or item.get("outcome"))
            reason = reason.replace("sync_development failed: ", "")
            reason = reason.split(";")[0].split(": ")[0][:80]
            held_by_reason[reason] = held_by_reason.get(reason, 0) + 1
    for entry in report.get("preview_held") or []:
        key = f"preview: {entry.get('reason')}"
        held_by_reason[key] = held_by_reason.get(key, 0) + 1
    mix = {}
    for item in items:
        level = item.get("confidence") or "none"
        mix[level] = mix.get(level, 0) + 1
    counts = report.get("counts") or {}
    total = counts.get("total") or {}
    size = int(report.get("catalog_size") or 0)
    outstanding = int(total.get("candidates") or 0)
    sent = sum(1 for i in items if i.get("outcome") in ("sent", "accepted")
               or i.get("sent"))
    accepted = sum(1 for i in items if i.get("outcome") == "accepted"
                   or i.get("accepted"))
    if report.get("live") and not any(i.get("accepted") for i in items):
        # The Atlas lane records an accepted live send as `sent`.
        accepted = sum(1 for i in items if i.get("outcome") == "sent")
    spend = report.get("spend_today") or {}
    earlier = report.get("sent_earlier_today") or {}
    earlier_total = int(earlier.get("new") or 0) + int(earlier.get("update") or 0)
    return {
        "sent": sent,
        "accepted": accepted,
        "sent_earlier_today": earlier_total,
        "deferred": sum(1 for i in items if i.get("outcome") == "deferred_rate_limited"),
        "rate_limited": report.get("rate_limited"),
        "held_by_reason": held_by_reason,
        "confidence_mix": mix,
        "catalog_size": size,
        # Candidates are counted before today's sends; an accepted item is current.
        "current_on_site": max(0, size - outstanding + accepted) if size else None,
        "outstanding": max(0, outstanding - accepted),
        "spend_today_usd": round(sum(v.get("list_cost", 0) for v in spend.values()), 4),
        "spend_by_purpose": spend,
    }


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
    summary = summarize(report)
    held_text = ", ".join(f"{k} ×{v}" for k, v in summary["held_by_reason"].items()) or "none"
    mix_text = ", ".join(f"{k} {v}" for k, v in sorted(summary["confidence_mix"].items())) or "none"
    spend_text = ", ".join(f"{k} ${v['list_cost']} ({v['calls']} calls)"
                           for k, v in summary["spend_by_purpose"].items()) or "none"
    lines += [
        f"- write_text: {report.get('write_text')}",
        "",
        "## Summary",
        "",
        f"- sent {summary['sent']}, accepted {summary['accepted']}; "
        f"accepted by earlier runs today {summary['sent_earlier_today']}",
        f"- deferred to the next hourly run (rate limit): {summary['deferred']}",
        f"- held: {held_text}",
        f"- confidence (selected items): {mix_text}",
        f"- coverage: {summary['current_on_site']} of {summary['catalog_size']} current on the site; "
        f"{summary['outstanding']} outstanding",
        f"- model spend today: ${summary['spend_today_usd']} — {spend_text}",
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
        "| slug | class | revision | outcome | confidence | warnings | held reason | missing reasons |",
        "| --- | --- | ---: | --- | --- | --- | --- | --- |",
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
            f"| {esc(item.get('confidence') or '—')} "
            f"| {esc(warnings)} | {esc(held)} | {esc(missing_text)} |")
    if not report.get("items"):
        lines.append("| — | — | — | — | — | — | — | — |")
    checked = [item for item in report.get("items") or []
               if item.get("validation") is not None or item.get("live_check")]
    if checked:
        lines += ["", "## Validation", "",
                  "| slug | published now | record check | live pages |",
                  "| --- | --- | --- | --- |"]
        for item in checked:
            found = "; ".join(item.get("validation") or []) or "ok"
            lines.append(
                f"| {esc(item.get('slug'))} | {'yes' if item.get('published_now') else 'no'} "
                f"| {esc(found)} | {esc(item.get('live_check') or '—')} |")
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
        f"- held at preview (media origin): {', '.join(e['slug'] + ' (' + e['reason'] + ')' for e in report.get('preview_held') or []) or 'none'}",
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


def _sent_today(ledger, day):
    """Items this site already accepted today, from the revision ledger.

    The ingestion API accepts one replace batch per site per hour, so a day's
    quota is sent over several hourly runs; each run subtracts what earlier
    runs sent. Revision 1 is a new listing; a later revision is an update.
    """
    conn = getattr(ledger, "conn", None)
    if conn is None:
        return {"new": 0, "update": 0}
    try:
        rows = conn.execute(
            """SELECT revision FROM ingestion_revisions
                WHERE site_id=? AND source=? AND substr(recorded_at, 1, 10)=?""",
            (ledger.site_id, ledger.source, day.isoformat()),
        ).fetchall()
    except Exception:
        return {"new": 0, "update": 0}
    new = sum(1 for row in rows if int(row[0] or 0) == 1)
    return {"new": new, "update": len(rows) - new}


def _rate_limit_retry_after(exc):
    body = getattr(exc, "body", None)
    if isinstance(body, dict):
        for key in ("retryAfter", "retry_after"):
            if body.get(key) is not None:
                return body.get(key)
    return None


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

    preview_held = []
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
            if str(exc) in PREVIEW_HOLD_REASONS:
                preview_held.append({"slug": slug, "reason": str(exc)})
                continue
            raise
        if result.get("changed") is True:
            preview_cache[slug] = result
            change_candidates.append((current, slug))

    # Deterministic order within each class.
    # A listing whose source just expired goes first: until it is updated the
    # site shows a price nobody can stand behind (owner 2026-12-22).
    expired = _source_expired_slugs(conn)
    change_candidates.sort(key=lambda pair: (
        0 if pair[1] in expired else 1,
        pair[0].get("revision") or 0,
        pair[0].get("recorded_at") or "",
        pair[1],
    ))
    ranked_new = []
    for slug in new_slugs:
        media_count, has_cover = _media_rank(conn, slug)
        # A new listing whose source has expired has no price to offer: last.
        ranked_new.append((1 if slug in expired else 0, -media_count,
                           0 if has_cover else 1, slug))
    ranked_new.sort()
    ranked_new_slugs = [entry[-1] for entry in ranked_new]

    selected = []
    sent_today = _sent_today(ledger, day)
    delta_change = max(0, int(effective_limits.get("change", 0)))
    delta_new = max(0, int(effective_limits.get("new", 0)) - sent_today["new"])
    delta_recovery = max(0, int(effective_limits.get("recovery", 0)))
    # Updates already sent today use the change slots first, then recovery.
    updates_left = sent_today["update"]
    used = min(updates_left, delta_change)
    delta_change -= used
    delta_recovery = max(0, delta_recovery - (updates_left - used))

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
        try:
            result = drip_preview.preview(
                slug, ledger=ledger, site_id=site_id, write_text=write_text)
        except ValueError as exc:
            if str(exc) in PREVIEW_HOLD_REASONS:
                preview_held.append({"slug": slug, "reason": str(exc)})
                continue
            raise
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
            if _item_clean(item, item_receipt, entry["missing_reasons"]):
                entry["outcome"] = "clean"
            else:
                entry["outcome"] = "held_unclean"
                entry["held_reason"] = _unclean_reason(item, item_receipt)
    receipt = receipts[0] if receipts else None

    clean_entries = [entry for entry in dry_run_entries
                     if entry["outcome"] == "clean"]
    live_receipts = []
    sent_entries = []
    rate_limited = None
    batches_sent = []
    if live and clean_entries:
        for chunk in _chunks(clean_entries, stamp):
            if rate_limited is not None:
                for entry in chunk:
                    entry["outcome"] = "deferred_rate_limited"
                continue
            clean_items = [entry["item"] for entry in chunk]
            chunk_receipt = client.dry_run(
                clean_items, mode="replace", sent_at=stamp)
            live_receipts.append(chunk_receipt)
            try:
                submitted = client.submit_reviewed_replace(
                    clean_items, sent_at=stamp, receipt=chunk_receipt,
                    missing_by_id={entry["item"]["externalId"]: entry["missing_reasons"]
                                   for entry in chunk})
            except ingestion_client.IngestionAPIError as exc:
                if exc.status != 429:
                    raise
                # One replace batch per site per hour: the next hourly run
                # sends the rest. Nothing in this chunk reached the site.
                rate_limited = {"code": exc.code,
                                "retry_after": _rate_limit_retry_after(exc)}
                log.warning("[%s] ingestion rate limit; %d items deferred to the "
                            "next run", site_id, len(chunk))
                for entry in chunk:
                    entry["outcome"] = "deferred_rate_limited"
                continue
            # The platform queues a batch (202) and processes items after;
            # keep where to read the batch so the day's verification can.
            if isinstance(submitted, dict):
                batches_sent.append({
                    key: submitted.get(key) for key in
                    ("batchId", "status", "location", "bodyHash", "createdAt")})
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
        elif outcome in {"clean", "deferred_rate_limited"}:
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
            "confidence": _item_confidence_level(entry.get("item")),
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
        "preview_held": preview_held,
        "counts": counts,
        "sent_earlier_today": sent_today,
        "rate_limited": rate_limited,
        "batches_sent": batches_sent,
        "catalog_size": len(active),
        "spend_today": _spend_today(conn, day),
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


# ── Susi Wix lane (owner D3, 2026-12-22) ────────────────────────────────────
# The Atlas lane sends an ingestion batch. Susi is a different consumer: the
# same cadence selection and per-site frozen text feed `wix_service` directly
# through a zero-defect `susi_preview` gate. No ingestion client is involved.


def _susi_empty(value):
    if value is None:
        return True
    if isinstance(value, str):
        return not value.strip()
    if isinstance(value, (list, tuple, dict, set)):
        return not value
    return False


def _susi_listing_link(slug):
    link = db.get_wix_link(slug)
    if not link:
        return None
    if str(link.get("link_state") or "").strip().casefold() == "retired":
        return None
    collection = str(link.get("collection_id") or "").strip()
    if collection and collection != "Listings":
        return None
    return link


def _susi_projection(slug, revision, site_id, day):
    from . import ingestion_projection
    try:
        return ingestion_projection.project_listing(
            slug, revision, site_id=site_id, today=day)
    except Exception:  # noqa: BLE001 - selection/reporting must not crash
        log.debug("Susi projection unavailable for %s", slug, exc_info=True)
        return None


def _susi_semantic_hash(slug, revision, site_id, day):
    projected = _susi_projection(slug, revision, site_id, day)
    item = projected.get("item") if isinstance(projected, dict) else None
    if not isinstance(item, dict):
        return None
    try:
        return ingestion_client.semantic_item_hash(item)
    except Exception:  # noqa: BLE001
        return None


def _susi_confidence_level(slug, revision, site_id, day):
    projected = _susi_projection(slug, revision, site_id, day)
    confidence = projected.get("confidence") if isinstance(projected, dict) else None
    if isinstance(confidence, dict) and confidence.get("level"):
        return str(confidence["level"])
    return None


def _susi_html_paragraphs(text):
    paragraphs = [part.strip() for part in str(text or "").split("\n\n")
                  if part.strip()]
    if not paragraphs:
        paragraphs = [str(text or "").strip()]
    return "".join(
        "<p>{}</p>".format(html.escape(part).replace("\n", "<br>"))
        for part in paragraphs if part
    )


def _susi_text_complete(frozen):
    if not isinstance(frozen, dict):
        return False
    for locale in ("en", "es"):
        block = frozen.get(locale)
        if not isinstance(block, dict):
            return False
        for field in ("summary", "brief"):
            if not str(block.get(field) or "").strip():
                return False
    return True


_SUSI_TEXT_FIELDS = ("summary", "description", "metaDescription",
                     "summaryEs", "descriptionEs", "metaDescriptionEs")


def _susi_row_findings(slug, remote_data):
    """`susi_validate.check_row` for a live row; a row that cannot be checked
    counts as one with findings."""
    from . import susi_validate, wix_service

    dev = db.get_development(slug)
    if not dev:
        return ["no development"]
    try:
        findings = susi_validate.check_row(dev, remote_data)
    except Exception as exc:  # noqa: BLE001
        return [f"validation failed: {exc.__class__.__name__}: {exc}"]
    # `city` is written once on create and never by an update, so a write
    # cannot fix it; it alone must not pick the row every day.
    findings = [f for f in findings if not f.startswith("city:")]
    if db.get_latest_publication_revision(slug, "mcp") is None:
        # With no approved publication the write is limited to the fields an
        # expired source owns (`wix_service.EXPIRY_FIELDS`, D4): prose and
        # other facts cannot change, so only those findings select the row.
        findings = [f for f in findings
                    if f.split(":", 1)[0] in wix_service.EXPIRY_FIELDS]
    return findings


def _susi_text_view(remote_data):
    """The live row as the text writer sees it: failing prose counts as empty.

    Existing Susi prose is kept unless it states what listing prose never may
    (a price, a currency, a year, availability, delivery, a yield) or its
    Spanish twin is the English text (`susi_validate.prose_findings`). Then all
    of it is replaced by the checked per-site text, so English and Spanish stay
    one consistent set (owner, 2026-12-23).
    """
    from . import susi_validate

    if not isinstance(remote_data, dict) or not remote_data:
        return remote_data
    if not susi_validate.prose_findings(remote_data):
        return remote_data
    view = dict(remote_data)
    for key in _SUSI_TEXT_FIELDS:
        view[key] = ""
    return view


def _susi_remote_text_complete(remote_data):
    """True when the live row already has every text field filled."""
    if not isinstance(remote_data, dict) or not remote_data:
        return False
    return all(not _susi_empty(remote_data.get(key)) for key in _SUSI_TEXT_FIELDS)


def _susi_text_for(slug, conn, write_text):
    """Return (frozen_site_text, name) for the site, writing missing text."""
    from . import site_text, susi_preview

    dev = db.get_development(slug)
    if not dev:
        return None, slug
    name = str(dev.get("name") or slug).strip()
    payload = susi_preview.catalog.build_payload(dev)
    facts = susi_preview._site_facts(dev, payload)
    frozen = site_text.frozen_site_text(
        slug, name, facts, SUSI_SITE_ID, conn=conn)
    if frozen is None and write_text:
        result = site_text.write_site_text(
            slug, name, facts, SUSI_SITE_ID, conn=conn)
        if isinstance(result, dict) and isinstance(result.get("copy"), dict):
            frozen = result["copy"]
        else:
            frozen = site_text.frozen_site_text(
                slug, name, facts, SUSI_SITE_ID, conn=conn)
    return frozen, name


def _susi_generated_content(frozen, name, remote_data):
    """The frozen per-site text, filling only keys whose remote value is empty.

    `_CONTENT_OWNED_FIELDS` makes a bundle key own its public field, so the
    bundle is built against the live row: non-empty English prose is left to
    `_pinned_copy` (or passed through when Spanish ownership forces the public
    field to be supplied), and non-empty Spanish twins are passed through
    unchanged because `_FACT_OWNED_CLEARABLE` clears a twin the bundle omits.
    """
    if not isinstance(frozen, dict):
        return {}
    remote = remote_data if isinstance(remote_data, dict) else {}
    english = frozen.get("en") if isinstance(frozen.get("en"), dict) else {}
    spanish = frozen.get("es") if isinstance(frozen.get("es"), dict) else {}
    en_summary = str(english.get("summary") or "").strip()
    en_brief = str(english.get("brief") or "").strip()
    built: dict = {}

    # summary -> intro_html; description -> description_html. Supplying
    # description_html also makes `_CONTENT_OWNED_FIELDS["summary"]` own the
    # summary, so an existing non-empty summary is carried through when only
    # the description is being filled.
    existing_summary = remote.get("summary")
    existing_description = remote.get("description")
    fill_summary = bool(en_summary and _susi_empty(existing_summary))
    fill_description = bool(en_summary and _susi_empty(existing_description))
    if fill_summary:
        built["intro_html"] = en_summary
    if fill_description:
        built["description_html"] = _susi_html_paragraphs(en_summary)
        if not fill_summary and not _susi_empty(existing_summary):
            built["intro_html"] = str(existing_summary)
    if en_brief and _susi_empty(remote.get("metaDescription")):
        built["meta_description"] = en_brief

    # Spanish twins live on the row beside the English ones. Preserve what is
    # there and fill only the empty keys; titleEs follows the listing name only
    # when the row has none.
    es: dict = {}
    existing_es_summary = remote.get("summaryEs")
    existing_es_description = remote.get("descriptionEs")
    existing_es_meta = remote.get("metaDescriptionEs")
    es_summary = str(spanish.get("summary") or "").strip()
    es_brief = str(spanish.get("brief") or "").strip()
    if not _susi_empty(existing_es_summary):
        es["intro_html"] = str(existing_es_summary)
    elif es_summary:
        es["intro_html"] = es_summary
    if not _susi_empty(existing_es_description):
        es["description_html"] = str(existing_es_description)
    elif es_summary:
        es["description_html"] = _susi_html_paragraphs(es_summary)
    if not _susi_empty(existing_es_meta):
        es["meta_description"] = str(existing_es_meta)
    elif es_brief:
        es["meta_description"] = es_brief
    title_es = str(remote.get("titleEs") or "").strip() or name
    if title_es:
        es["seo_title"] = title_es
    if es:
        built["es"] = es
    return built


def _susi_remote_index(remote_items):
    from . import susi_preview
    by_id: dict = {}
    by_slug: dict = {}
    for raw in remote_items or []:
        if not isinstance(raw, dict):
            continue
        try:
            view = susi_preview._remote_row(raw)
        except Exception:  # noqa: BLE001
            continue
        if view.get("item_id"):
            by_id[str(view["item_id"])] = view
        if view.get("slug"):
            by_slug.setdefault(str(view["slug"]), view)
    return by_id, by_slug


def _susi_preview_row(slug, conn, remote_items, remote_source):
    from . import susi_preview
    result = susi_preview.preview_all(
        snapshot_path=SUSI_SNAPSHOT_PATH,
        conn=conn,
        slugs=[slug],
        remote_items=remote_items,
        remote_source=remote_source,
    )
    rows = result.get("rows") if isinstance(result, dict) else None
    if not isinstance(rows, list):
        return None
    for row in rows:
        if isinstance(row, dict) and row.get("slug") == slug:
            return row
    return None


def _susi_defect_reason(row):
    defects = row.get("defects") if isinstance(row, dict) else None
    if not isinstance(defects, list) or not defects:
        return None
    parts = []
    for defect in defects:
        if not isinstance(defect, dict):
            parts.append(str(defect))
            continue
        kind = defect.get("kind") or "?"
        detail = defect.get("detail") or ""
        parts.append(f"{kind}: {detail}" if detail else str(kind))
    return "; ".join(parts)


def run_susi(site_id, *, live=False, today=None, limits=DEFAULT_LIMITS,
             write_text=True, remote_items=None, publish=True,
             live_wait=SUSI_LIVE_WAIT_SECONDS, sleep=None, get=None):
    """Select, gate, and (when live) write, validate and show the Susi listings.

    A row is written hidden, read back and checked against its record
    (`susi_validate.check_row`). A hidden row that passes is published and its
    live English and Spanish pages are checked (`check_live`) until they show
    it or `live_wait` runs out; a row whose pages never show it is hidden again.
    A live row is never hidden by this lane: its findings are reported.
    """
    import time as _time

    from . import susi_preview, susi_validate, wix_service

    sleep = sleep or _time.sleep

    if not site_id:
        raise ValueError("site_id is required")
    day = _day(today)
    effective_limits = dict(DEFAULT_LIMITS)
    if limits:
        effective_limits.update(limits)
    conn = db.get_conn()
    ledger = ingestion_client.RevisionLedger(conn, site_id=site_id)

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

    if remote_items is None:
        try:
            remote_items = susi_preview.fetch_remote_items()
            remote_source = "live_api"
        except Exception as exc:  # noqa: BLE001 - snapshot fallback like preview
            log.warning("Susi remote read failed (%s); using snapshot", exc)
            try:
                remote_items = susi_preview._load_snapshot(SUSI_SNAPSHOT_PATH)
            except Exception:
                remote_items = []
            remote_source = f"snapshot_fallback:{exc.__class__.__name__}: {exc}"
    else:
        remote_source = "remote_items"
    remote_by_id, _remote_by_slug = _susi_remote_index(remote_items)

    recovery_candidates = []
    change_candidates = []
    new_slugs = []
    for slug in active:
        link = _susi_listing_link(slug)
        current = ledger.current(slug)
        if link is not None:
            view = remote_by_id.get(str(link.get("item_id") or ""))
            if view and (view.get("current") or {}).get("published") is False:
                # Written hidden and waiting to be shown: it goes first, and it
                # is not skipped for being unchanged since it was written.
                recovery_candidates.append((current, slug))
                continue
            if view and _susi_row_findings(slug, view.get("current") or {}):
                # The live row disagrees with its record (a withdrawn price,
                # prose that states one): it needs a write even when the
                # projection has not moved since the ledger last recorded it.
                change_candidates.append((current, slug))
                continue
            if current is not None:
                revision = int(current.get("revision") or 1)
                digest = _susi_semantic_hash(slug, revision, site_id, day)
                if digest is not None and digest == current.get("semantic_hash"):
                    continue
            change_candidates.append((current, slug))
        else:
            new_slugs.append(slug)

    # A listing whose source just expired goes first: until it is updated the
    # site shows a price nobody can stand behind (owner 2026-12-22).
    expired = _source_expired_slugs(conn)
    change_candidates.sort(key=lambda pair: (
        0 if pair[1] in expired else 1,
        (pair[0] or {}).get("revision") or 0,
        (pair[0] or {}).get("recorded_at") or "",
        pair[1],
    ))
    ranked_new = []
    for slug in new_slugs:
        media_count, has_cover = _media_rank(conn, slug)
        # A new listing whose source has expired has no price to offer: last.
        ranked_new.append((1 if slug in expired else 0, -media_count,
                           0 if has_cover else 1, slug))
    ranked_new.sort()
    ranked_new_slugs = [entry[-1] for entry in ranked_new]

    delta_recovery = max(0, int(effective_limits.get("recovery", 0)))
    delta_change = max(0, int(effective_limits.get("change", 0)))
    delta_new = max(0, int(effective_limits.get("new", 0)))
    selected = []
    recovery_candidates.sort(key=lambda pair: pair[1])
    for current, slug in recovery_candidates[:delta_recovery]:
        selected.append({"class": "recovery", "slug": slug, "current": current})
    for current, slug in change_candidates[:delta_change]:
        selected.append({"class": "change", "slug": slug, "current": current})
    for slug in ranked_new_slugs[:delta_new]:
        selected.append({"class": "new", "slug": slug, "current": None})

    counts = {
        cls: {"candidates": 0, "selected": 0, "held": 0, "clean": 0, "sent": 0}
        for cls in CLASSES
    }
    counts["recovery"]["candidates"] = len(recovery_candidates)
    counts["change"]["candidates"] = len(change_candidates)
    counts["new"]["candidates"] = len(new_slugs)

    report_items = []
    for selected_entry in selected:
        cls = selected_entry["class"]
        slug = selected_entry["slug"]
        current = selected_entry.get("current")
        revision = int(current.get("revision") or 0) + 1 if current else 1
        entry = {
            "slug": slug,
            "class": cls,
            "revision": revision,
            "outcome": None,
            "dry_run_outcome": None,
            "warnings": [],
            "held_reason": None,
            "missing_reasons": [],
            "confidence": _susi_confidence_level(slug, revision, site_id, day),
            "sent": False,
            "accepted": False,
            "item": None,
        }
        counts[cls]["selected"] += 1
        report_items.append(entry)

        link = _susi_listing_link(slug)
        remote_view = None
        if link is not None and link.get("item_id"):
            remote_view = remote_by_id.get(str(link["item_id"]))
        remote_data = _susi_text_view(
            remote_view.get("current") if remote_view else {})

        expiry_only = bool(
            remote_view
            and db.get_latest_publication_revision(slug, "mcp") is None
            and wix_service.expired_source_update(slug))
        if expiry_only or _susi_remote_text_complete(remote_data):
            # New text only fills empty fields (D3), so a row whose text is all
            # there needs none: no model call, and a fact update (an expired
            # source above all) is not held behind a text writer. A row written
            # expiry-only (D4, no publication) takes no text at all.
            frozen = {}
            name = str((db.get_development(slug) or {}).get("name") or slug).strip()
        else:
            try:
                frozen, name = _susi_text_for(slug, conn, write_text)
            except Exception as exc:  # noqa: BLE001 - model/unavailable hold
                entry["outcome"] = "held_incomplete"
                entry["held_reason"] = f"site_text unavailable: {exc}"
                continue
            if not _susi_text_complete(frozen):
                entry["outcome"] = "held_incomplete"
                entry["held_reason"] = (
                    "site_text_missing" if frozen is None
                    else "site_text incomplete for site")
                continue

        try:
            preview_row = _susi_preview_row(
                slug, conn, remote_items, remote_source)
        except Exception as exc:  # noqa: BLE001
            entry["outcome"] = "held_preview"
            entry["held_reason"] = f"preview failed: {exc}"
            continue
        if preview_row is None:
            entry["outcome"] = "held_preview"
            entry["held_reason"] = "preview returned no row for slug"
            continue
        defects = _susi_defect_reason(preview_row)
        if defects:
            entry["outcome"] = "held_defect"
            entry["held_reason"] = defects
            continue

        generated = _susi_generated_content(frozen, name, remote_data)

        try:
            result = wix_service.sync_development(
                slug,
                confirmation=wix_service.confirmation_token(slug),
                generated_content_override=generated,
                dry_run=not live,
                drip_lane=True,
            )
        except Exception as exc:  # noqa: BLE001 - report, do not lose batch
            entry["outcome"] = "held_wix_error"
            entry["held_reason"] = f"sync_development failed: {exc}"
            continue

        status = str((result or {}).get("status") or "")
        if not live:
            entry["dry_run_outcome"] = status or None
            entry["outcome"] = "clean"
            continue
        if status != "succeeded":
            entry["outcome"] = "held_wix_error"
            entry["held_reason"] = (
                f"sync_development returned status {status!r}")
            continue
        entry["sent"] = True
        item_id = str((result or {}).get("item_id") or "").strip()
        try:
            headers = wix_service._headers()
            remote = wix_service._read_linked_item(item_id, headers)
        except Exception as exc:  # noqa: BLE001
            entry["outcome"] = "held_readback"
            entry["held_reason"] = f"readback failed: {exc}"
            continue
        remote_data = wix_service._item_data(remote or {})
        remote_id = wix_service._item_id(remote or {})
        if not item_id or (remote_id and str(remote_id) != item_id):
            entry["outcome"] = "held_readback"
            entry["held_reason"] = (
                f"readback returned item {remote_id!r}, expected {item_id!r}")
            continue
        entry["readback"] = {
            "item_id": remote_id or item_id,
            "published": remote_data.get("published"),
            "draft": str(remote_data.get("_publishStatus") or "").upper() == "DRAFT",
        }
        if remote_data.get("confidence"):
            entry["confidence"] = str(remote_data.get("confidence"))
        try:
            findings = susi_validate.check_row(db.get_development(slug) or {}, remote_data)
        except Exception as exc:  # noqa: BLE001 - an unchecked row is not shown
            findings = [f"validation failed: {exc.__class__.__name__}: {exc}"]
        entry["validation"] = findings
        hidden = remote_data.get("published") is False
        if findings and hidden:
            # Written, but not shown: the row stays hidden until it passes.
            entry["outcome"] = "held_validation"
            entry["held_reason"] = "; ".join(findings)
            continue
        if hidden and publish:
            try:
                wix_service.set_listing_published(
                    slug, item_id, True,
                    confirmation=wix_service.confirmation_token(slug))
            except Exception as exc:  # noqa: BLE001
                entry["outcome"] = "held_publish"
                entry["held_reason"] = f"publish failed: {exc}"
                continue
            entry["published_now"] = True
            entry["readback"]["published"] = True
        entry["outcome"] = "accepted"
        entry["accepted"] = True
        entry["live_row"] = remote_data
        projected = _susi_projection(slug, revision, site_id, day)
        item = projected.get("item") if isinstance(projected, dict) else None
        if isinstance(item, dict):
            try:
                ledger.record_item(item)
                if getattr(conn, "commit", None):
                    conn.commit()
            except Exception as exc:  # noqa: BLE001
                log.warning("Susi ledger record failed for %s: %s", slug, exc)
        else:
            log.warning("Susi ledger item unavailable for %s", slug)

    # The live pages: a published row is only delivered when both locales show
    # it. The site caches its CMS read for minutes, so this waits for it.
    pending = [entry for entry in report_items
               if live and entry.get("accepted") and entry.get("live_row")
               and (entry.get("readback") or {}).get("published")]
    deadline = _time.monotonic() + max(0, int(live_wait or 0))
    last: dict = {}
    while pending:
        still = []
        for entry in pending:
            row = dict(entry["live_row"])
            row["published"] = True
            found = susi_validate.check_live(row, get=get)
            last[entry["slug"]] = found
            if found:
                still.append(entry)
            else:
                entry["live_check"] = "ok"
        pending = still
        if not pending or _time.monotonic() >= deadline:
            break
        sleep(SUSI_LIVE_POLL_SECONDS)
    for entry in pending:
        found = last.get(entry["slug"]) or ["not checked"]
        entry["live_check"] = "; ".join(found)
        if entry.get("published_now"):
            # Shown but not on the site: hidden again, so a broken page is not
            # left up; the next run picks it up as recovery.
            try:
                wix_service.set_listing_published(
                    entry["slug"], str(entry["readback"].get("item_id") or ""), False,
                    confirmation=wix_service.confirmation_token(entry["slug"]))
                entry["readback"]["published"] = False
            except Exception as exc:  # noqa: BLE001
                entry["live_check"] += f"; hiding again failed: {exc}"
            entry["outcome"] = "held_live_check"
            entry["held_reason"] = f"live page check failed: {entry['live_check']}"
            entry["accepted"] = False

    for entry in report_items:
        outcome = entry.get("outcome")
        cls = entry["class"]
        if outcome in {"accepted", "clean"}:
            counts[cls]["clean"] += 1
        else:
            counts[cls]["held"] += 1
        if outcome == "accepted":
            counts[cls]["sent"] += 1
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
            "semantic_hash": None,
            "revision": entry["revision"],
            "outcome": entry["outcome"],
            "dry_run_outcome": entry.get("dry_run_outcome"),
            "warnings": entry.get("warnings") or [],
            "held_reason": entry.get("held_reason"),
            "missing_reasons": entry.get("missing_reasons") or [],
            "confidence": entry.get("confidence"),
            "sent": bool(entry.get("sent")),
            "accepted": bool(entry.get("accepted")),
            "readback": entry.get("readback"),
            "validation": entry.get("validation"),
            "published_now": bool(entry.get("published_now")),
            "live_check": entry.get("live_check"),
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
        "skipped_held": [],
        "counts": counts,
        "catalog_size": len(active),
        "spend_today": _spend_today(conn, day),
        "items": public_items,
        "site_text": usage,
        "receipt_body_hash": None,
        "live_receipt_body_hash": None,
        "receipt_body_hashes": [],
        "live_receipt_body_hashes": [],
        "lane": "susi",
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


__all__ = ["DEFAULT_LIMITS", "CLASSES", "SUSI_SITE_ID", "run", "run_susi"]
