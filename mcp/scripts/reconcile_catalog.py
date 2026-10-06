#!/usr/bin/env python3
"""Reconcile legacy Drive and Webflow evidence into durable MCP state.

The default mode is a dry run. ``--apply`` writes only MCP mapping, scan-state,
review-case, and Webflow-link rows. It never creates, updates, archives, or
publishes a Drive/Webflow item.

Examples:
  python scripts/reconcile_catalog.py
  python scripts/reconcile_catalog.py --apply
  python scripts/reconcile_catalog.py --apply --dev 404-tulum
"""
from __future__ import annotations

import argparse
import json
import logging
import sys
from collections import Counter, defaultdict
from datetime import datetime, timezone
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))
sys.path.insert(0, str(Path(__file__).resolve().parent))

from mcp_server import config, db, mapping_service, webflow_service  # noqa: E402
import import_webflow_locations as location_matcher  # noqa: E402
import sync_webflow_lean as webflow_api  # noqa: E402


logging.basicConfig(
    level=getattr(config, "LOG_LEVEL", logging.INFO),
    format="%(asctime)s - %(levelname)s - %(name)s - %(message)s",
)
log = logging.getLogger("reconcile_catalog")

ELIGIBLE_LIFECYCLE = {"candidate", "active"}
AUDIT_REVIEW_STATES = {
    "shared_parent", "content_mismatch", "empty_folder", "dead_folder",
    "error_folder", "no_folder",
}


def _load_drive_audit() -> dict[str, dict]:
    path = Path(config.DATA_DIR) / "drive_audit_report.json"
    try:
        payload = json.loads(path.read_text())
    except (OSError, TypeError, ValueError):
        return {}
    findings = {}
    for finding in payload.get("findings") or []:
        slug = finding.get("slug")
        if slug and finding.get("state") in AUDIT_REVIEW_STATES:
            findings[slug] = finding
    return findings


def _dev_records(devs: list[dict]) -> dict[str, dict]:
    records = {}
    for dev in devs:
        slug = dev["slug"]
        records[slug] = {
            "dev": dev,
            "docs": db.get_documents(slug),
            "mapping": db.get_current_drive_mapping(slug),
            "crawl": db.get_crawl_state(slug) or {},
            "scan": db.get_drive_scan_state(slug) or {},
        }
    return records


def _folder_groups(records: dict[str, dict]) -> dict[str, list[str]]:
    groups: dict[str, list[str]] = defaultdict(list)
    for slug, record in records.items():
        dev = record["dev"]
        mapping = record["mapping"]
        folder_id = (mapping or {}).get("folder_id") or dev.get("drive_folder_id")
        if folder_id and dev.get("lifecycle_state") in ELIGIBLE_LIFECYCLE:
            groups[folder_id].append(slug)
    return {folder_id: slugs for folder_id, slugs in groups.items() if len(slugs) > 1}


def _source_evidence(record: dict, *, reason: str, audit: dict | None = None,
                     duplicate_slugs: list[str] | None = None) -> dict:
    dev = record["dev"]
    mapping = record["mapping"] or {}
    crawl = record["crawl"]
    return {
        "reconciliation": "legacy_crawl",
        "reason": reason,
        "dev_slug": dev["slug"],
        "folder_id": mapping.get("folder_id") or dev.get("drive_folder_id"),
        "mapping_id": mapping.get("id"),
        "mapping_state": mapping.get("mapping_state"),
        "crawl_status": crawl.get("status"),
        "files_found": crawl.get("files_found") or 0,
        "files_downloaded": crawl.get("files_downloaded") or 0,
        "crawl_finished_at": crawl.get("finished_at"),
        "document_count": len(record["docs"]),
        "audit": audit or None,
        "duplicate_slugs": duplicate_slugs or [],
    }


def _source_plan(records: dict[str, dict], selected: set[str],
                 audit_findings: dict[str, dict]) -> tuple[list[dict], dict]:
    duplicate_folders = _folder_groups(records)
    actions = []
    counts = Counter()

    for slug, record in records.items():
        if selected and slug not in selected:
            continue
        dev = record["dev"]
        mapping = record["mapping"]
        crawl = record["crawl"]
        docs = record["docs"]
        if dev.get("lifecycle_state") not in ELIGIBLE_LIFECYCLE:
            counts["skipped_lifecycle"] += 1
            continue
        if not mapping:
            counts["unmapped"] += 1
            continue

        if (mapping.get("mapping_state") == "verified"
                and mapping.get("folder_kind") == "development_root"):
            counts["already_verified"] += 1
            if (crawl.get("status") == "done" and (crawl.get("files_found") or 0) > 0
                    and docs and not record["scan"]):
                actions.append({
                    "kind": "backfill_scan_state",
                    "slug": slug,
                    "mapping_id": mapping["id"],
                    "evidence": _source_evidence(record, reason="verified_mapping_scan_backfill"),
                })
            continue

        if mapping.get("mapping_state") not in {"proposed", "unmapped"}:
            counts["existing_review_state"] += 1
            continue

        folder_id = mapping.get("folder_id") or dev.get("drive_folder_id")
        if folder_id in duplicate_folders:
            counts["ambiguous_duplicate"] += 1
            actions.append({
                "kind": "review",
                "case_type": "duplicate_root",
                "slug": slug,
                "mapping_id": mapping.get("id"),
                "evidence": _source_evidence(
                    record, reason="legacy_folder_shared_by_multiple_developments",
                    duplicate_slugs=duplicate_folders[folder_id],
                ),
            })
            continue

        audit = audit_findings.get(slug)
        if audit:
            state = audit.get("state")
            case_type = "shared_parent" if state == "shared_parent" else "identity_mismatch"
            counts[f"ambiguous_{state}"] += 1
            actions.append({
                "kind": "review",
                "case_type": case_type,
                "slug": slug,
                "mapping_id": mapping.get("id"),
                "evidence": _source_evidence(record, reason=f"drive_audit:{state}", audit=audit),
            })
            continue

        if crawl.get("status") != "done":
            counts["not_crawled"] += 1
            continue
        files_found = crawl.get("files_found") or 0
        if files_found <= 0:
            reason = "completed_crawl_without_files"
            case_type = "empty_source" if not docs else "pipeline_failure"
            counts["review_empty" if not docs else "review_crawl_docs_mismatch"] += 1
            actions.append({
                "kind": "review",
                "case_type": case_type,
                "slug": slug,
                "mapping_id": mapping.get("id"),
                "evidence": _source_evidence(record, reason=reason),
            })
            continue
        if not docs:
            counts["review_crawl_docs_mismatch"] += 1
            actions.append({
                "kind": "review",
                "case_type": "pipeline_failure",
                "slug": slug,
                "mapping_id": mapping.get("id"),
                "evidence": _source_evidence(record, reason="completed_crawl_without_documents"),
            })
            continue

        counts["safe_legacy_crawl"] += 1
        actions.append({
            "kind": "promote_mapping",
            "slug": slug,
            "mapping_id": mapping["id"],
            "evidence": _source_evidence(record, reason="unique_completed_crawl"),
        })

    return actions, dict(sorted(counts.items()))


def _apply_source_action(action: dict, *, actor: str) -> str:
    slug = action["slug"]
    evidence = action["evidence"]
    if action["kind"] == "review":
        severity = "high" if action["case_type"] in {"duplicate_root", "shared_parent", "identity_mismatch"} else "medium"
        db.open_review_case(
            action["case_type"], severity,
            f"Automatic source reconciliation requires review for {slug}",
            dev_slug=slug, mapping_id=action.get("mapping_id"), evidence=evidence,
            dedupe_key=f"reconcile:{action['case_type']}:{slug}",
        )
        return "reviewed"
    if action["kind"] == "backfill_scan_state":
        record = db.get_current_drive_mapping(slug)
        crawl = db.get_crawl_state(slug) or {}
        if not record or crawl.get("status") != "done":
            return "stale"
        db.backfill_drive_scan_success(
            slug, mapping_revision=record["revision"],
            file_count=crawl.get("files_found") or 0,
            observed_at=crawl.get("finished_at") or evidence.get("crawl_finished_at"),
        )
        db.mark_data_current(slug)
        return "scan_backfilled"
    mapping = mapping_service.reconcile_legacy_crawl_mapping(
        action["mapping_id"], evidence=evidence, actor=actor,
    )
    crawl = db.get_crawl_state(slug) or {}
    db.backfill_drive_scan_success(
        slug, mapping_revision=mapping["revision"],
        file_count=crawl.get("files_found") or 0,
        observed_at=crawl.get("finished_at") or evidence.get("crawl_finished_at"),
    )
    db.mark_data_current(slug)
    return "promoted"


def _active_items(collection_id: str) -> list[dict]:
    return [
        item for item in webflow_api.fetch_all_items(collection_id)
        if not item.get("isArchived") and not item.get("isDraft")
    ]


def _document_names(record: dict) -> list[str]:
    return [
        value
        for doc in record["docs"]
        for value in (doc.get("drive_name"), doc.get("drive_path"))
        if value
    ]


def _link_action(dev_slug: str, collection_kind: str, collection_id: str,
                 item_id: str, *, method: str, actions: list[dict],
                 counts: Counter) -> None:
    existing = db.get_webflow_link(dev_slug, collection_kind)
    if existing:
        if (existing.get("collection_id") == collection_id
                and existing.get("item_id") == item_id):
            counts["already_linked"] += 1
        else:
            counts["link_conflict"] += 1
            actions.append({
                "kind": "review",
                "case_type": "duplicate_webflow_link",
                "slug": dev_slug,
                "evidence": {
                    "collection_kind": collection_kind,
                    "existing": existing,
                    "candidate": {"collection_id": collection_id, "item_id": item_id},
                },
            })
        return
    counts["safe_link"] += 1
    actions.append({
        "kind": "link",
        "slug": dev_slug,
        "collection_kind": collection_kind,
        "collection_id": collection_id,
        "item_id": item_id,
        "match_method": method,
    })


def _webflow_plan(records: dict[str, dict], selected: set[str]) -> tuple[list[dict], dict]:
    devs = {
        slug: record["dev"] for slug, record in records.items()
        if record["dev"].get("lifecycle_state") in ELIGIBLE_LIFECYCLE
        and (not selected or slug in selected)
    }
    mcp_id = config.WEBFLOW_COLLECTION_ID
    property_id = config.WEBFLOW_PROPERTY_COLLECTION_ID
    if not mcp_id or not property_id:
        return [], {"status": "missing_collection_config"}

    mcp_items = _active_items(mcp_id)
    property_items = _active_items(property_id)
    actions: list[dict] = []
    summary = {
        "mcp_items": len(mcp_items), "property_items": len(property_items),
        "mcp": {}, "property": {},
    }

    mcp_by_slug: dict[str, list[dict]] = defaultdict(list)
    for item in mcp_items:
        mcp_slug = (item.get("fieldData") or {}).get("mcp-slug")
        if mcp_slug in devs:
            mcp_by_slug[mcp_slug].append(item)
    mcp_counts = Counter()
    for slug in devs:
        candidates = mcp_by_slug.get(slug, [])
        if len(candidates) == 1:
            item = candidates[0]
            _link_action(
                slug, webflow_service.MCP_COLLECTION, mcp_id, item["id"],
                method="exact_mcp_slug", actions=actions,
                counts=mcp_counts,
            )
        elif len(candidates) > 1:
            mcp_counts["ambiguous_identity"] += 1
            actions.append({
                "kind": "review", "case_type": "duplicate_webflow_link", "slug": slug,
                "evidence": {"reason": "multiple_mcp_items_for_mcp_slug", "item_ids": [i["id"] for i in candidates]},
            })
        else:
            mcp_counts["unmatched"] += 1
    summary["mcp"] = dict(sorted(mcp_counts.items()))

    property_by_id = {item.get("id"): item for item in property_items}
    refs_by_slug: dict[str, list[str]] = defaultdict(list)
    ref_to_slugs: dict[str, list[str]] = defaultdict(list)
    for item in mcp_items:
        fields = item.get("fieldData") or {}
        slug = fields.get("mcp-slug")
        ref = fields.get("listing-reference")
        if slug in devs and ref:
            refs_by_slug[slug].append(ref)
            ref_to_slugs[ref].append(slug)

    property_counts = Counter()
    fallback_candidates: dict[str, tuple[dict, str]] = {}
    reserved_property_ids: set[str] = set()
    for slug in devs:
        refs = refs_by_slug.get(slug, [])
        if len(refs) > 1 or (refs and len(ref_to_slugs[refs[0]]) > 1):
            property_counts["ambiguous_reference"] += 1
            continue
        if refs:
            ref = refs[0]
            if ref in property_by_id:
                reserved_property_ids.add(ref)
                _link_action(
                    slug, webflow_service.PROPERTY_COLLECTION, property_id, ref,
                    method="mcp_listing_reference", actions=actions,
                    counts=property_counts,
                )
            else:
                property_counts["stale_reference"] += 1
            continue

        item, method = location_matcher._find_item(
            devs[slug], property_items, _document_names(records[slug]),
        )
        if item:
            fallback_candidates[slug] = (item, method)
        elif method == "ambiguous":
            property_counts["ambiguous_match"] += 1
        else:
            property_counts["unmatched"] += 1

    fallback_by_item: dict[str, list[str]] = defaultdict(list)
    for slug, (item, _) in fallback_candidates.items():
        fallback_by_item[item["id"]].append(slug)
    for slug, (item, method) in fallback_candidates.items():
        item_id = item["id"]
        owners = fallback_by_item[item_id]
        if len(owners) > 1 or item_id in reserved_property_ids:
            property_counts["ambiguous_collision"] += 1
            actions.append({
                "kind": "review", "case_type": "duplicate_webflow_link", "slug": slug,
                "evidence": {
                    "reason": "property_item_matches_multiple_developments" if len(owners) > 1 else "property_item_reserved_by_reference",
                    "item_id": item_id, "candidate_slugs": owners,
                },
            })
            continue
        _link_action(
            slug, webflow_service.PROPERTY_COLLECTION, property_id, item_id,
            method=method, actions=actions, counts=property_counts,
        )
    summary["property"] = dict(sorted(property_counts.items()))
    summary["active_mcp_items"] = len(mcp_items)
    summary["active_property_items"] = len(property_items)
    return actions, summary


def _apply_webflow_action(action: dict, *, actor: str) -> str:
    if action["kind"] == "review":
        db.open_review_case(
            action["case_type"], "high",
            f"Automatic Webflow reconciliation requires review for {action['slug']}",
            dev_slug=action["slug"], evidence=action.get("evidence") or {},
            dedupe_key=f"reconcile:{action['case_type']}:{action['slug']}",
        )
        return "reviewed"
    webflow_service.link_existing(
        action["slug"], action["collection_kind"], action["collection_id"],
        action["item_id"], match_method=action["match_method"], actor=actor,
    )
    return "linked"


def main() -> None:
    parser = argparse.ArgumentParser(description=__doc__.splitlines()[1])
    parser.add_argument("--apply", action="store_true", help="Write safe local reconciliation results")
    parser.add_argument("--dry-run", action="store_true", help="Explicitly select the default report-only mode")
    parser.add_argument("--dev", action="append", default=[], help="Limit to development slug(s)")
    parser.add_argument("--skip-source", action="store_true")
    parser.add_argument("--skip-webflow", action="store_true")
    parser.add_argument("--report", default=str(Path(config.DATA_DIR) / "catalog_reconciliation_report.json"))
    args = parser.parse_args()
    if args.apply and args.dry_run:
        parser.error("--apply and --dry-run cannot be combined")

    config.ensure_dirs()
    db.init_db()
    selected = set(args.dev)
    records = _dev_records(db.list_developments(limit=100000, include_inactive=True))
    report = {
        "generated": datetime.now(timezone.utc).isoformat(),
        "mode": "apply" if args.apply else "dry_run",
        "selected": sorted(selected),
    }

    if not args.skip_source:
        source_actions, source_counts = _source_plan(records, selected, _load_drive_audit())
        source_result = {"counts": source_counts, "actions": source_actions}
        if args.apply:
            applied = Counter()
            for action in source_actions:
                applied[_apply_source_action(action, actor="catalog-reconciliation")] += 1
            source_result["applied"] = dict(sorted(applied.items()))
        report["source"] = source_result
    else:
        report["source"] = {"status": "skipped"}

    if not args.skip_webflow:
        webflow_actions, webflow_summary = _webflow_plan(records, selected)
        webflow_result = {"summary": webflow_summary, "actions": webflow_actions}
        if args.apply:
            applied = Counter()
            for action in webflow_actions:
                applied[_apply_webflow_action(action, actor="catalog-reconciliation")] += 1
            webflow_result["applied"] = dict(sorted(applied.items()))
        report["webflow"] = webflow_result
    else:
        report["webflow"] = {"status": "skipped"}

    report_path = Path(args.report)
    report_path.write_text(json.dumps(report, indent=2, ensure_ascii=True))
    print(json.dumps({
        "mode": report["mode"], "report": str(report_path),
        "source": report["source"].get("counts", report["source"].get("status")),
        "webflow": report["webflow"].get("summary", report["webflow"].get("status")),
        "action_count": len(report.get("source", {}).get("actions", [])) + len(report.get("webflow", {}).get("actions", [])),
    }, indent=2, sort_keys=True))


if __name__ == "__main__":
    main()
