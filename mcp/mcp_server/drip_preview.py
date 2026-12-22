"""Phase 3: project changed listings without advancing delivery state."""
import hashlib
import os
import requests

from . import atlas_media, config, db, drip_evidence, ingestion_client, ingestion_projection


def configured_client(*, site_id):
    """Require an explicit target; config loads the MCP .env at import time."""
    if db._running_under_tests():
        raise RuntimeError("Use an injected client in tests")
    token = os.environ.get("INGEST_API_TOKEN")
    if not token:
        raise RuntimeError("INGEST_API_TOKEN is not configured")
    # A dry run of a full batch can take over a minute on the platform side.
    return ingestion_client.IngestionClient(site_id=site_id, token=token, timeout=180.0)


def _get_origin(url, attempts=3):
    """GET a media origin; a transient network failure is retried, then held."""
    last = None
    for _ in range(attempts):
        try:
            return requests.get(url, timeout=30, allow_redirects=False)
        except requests.RequestException as exc:
            last = exc
    raise ValueError("origin_unreachable") from last


def verify_origin(row):
    prefix = config.WIRE_IMAGE_BASE_URL.rstrip("/") + "/"
    for key in ("url", "source_page"):
        if not row[key].startswith(prefix):
            raise ValueError("unexpected_origin")
        response = _get_origin(row[key])
        if response.status_code != 200:
            raise ValueError(f"{key}_unavailable")
        if key == "url":
            if hashlib.sha256(response.content).hexdigest() != row["sha256"]:
                raise ValueError("served_hash_mismatch")
        elif response.json() != {k: row[k] for k in (
                "sha256", "captured_at", "captured_at_basis", "usage_provenance")}:
            raise ValueError("served_evidence_mismatch")


def preview(slug, *, ledger=None, withdraw=False, replacement=None,
            site_id=None, write_text=True):
    previous = ledger.current(slug) if ledger is not None else None
    revision = previous["revision"] if previous else 1
    if withdraw:
        if not previous or replacement == slug:
            raise ValueError("invalid_withdrawal")
        result = {"item": {"externalId": slug, "revision": revision,
                           "withdrawn": True, "replacementSourceId": replacement}}
    else:
        dev = db.get_development(slug)
        if not dev or dev["lifecycle_state"] != "active":
            raise ValueError("not_active")
        rows, gaps = drip_evidence.manifest_rows(db.get_conn(), slug)
        manifest = atlas_media.build_media(rows)
        for row in manifest["media"] + manifest["constructionUpdates"]:
            verify_origin(row)
        if site_id is not None and write_text:
            from . import site_text
            first = ingestion_projection.project_listing(slug, revision)
            first_item = first.get("item") if isinstance(first, dict) else None
            first_item = first_item if isinstance(first_item, dict) else {}
            copy_en = ((first_item.get("copy") or {}).get("en") or {})
            name = copy_en.get("title") or dev.get("name") or slug
            facts = first_item.get("facts") if isinstance(first_item.get("facts"), dict) else {}
            if site_text.frozen_site_text(slug, name, facts, site_id) is None:
                site_text.write_site_text(slug, name, facts, site_id)
        if site_id is None:
            result = ingestion_projection.project_listing(slug, revision, media=manifest)
        else:
            result = ingestion_projection.project_listing(
                slug, revision, media=manifest, site_id=site_id)
        result["media_gaps"] = gaps
    item = result["item"]
    changed = not previous or ingestion_client.semantic_item_hash(item) != previous["semantic_hash"]
    if changed and previous:
        item["revision"] += 1
    result["changed"] = changed
    return result


def dry_run(client, slugs, *, backfill=False):
    for slug in dict.fromkeys(slugs):
        result = preview(slug, ledger=client.ledger)
        if backfill or result["changed"]:
            result["receipt"] = client.dry_run(
                [result["item"]], mode="backfill" if backfill else "replace")
        yield result
