# -*- coding: utf-8 -*-
"""
MCP Catalog — seed ingestion.

Reads the BaseTotal snapshot (metadata skeleton) and the dev_data/*.json
files (richer per-document links) from /REAIupdate as READ-ONLY inputs, and
merges them into the catalog DB.

Priority: dev_data metadata (more complete) > BaseTotal metadata.
The crawl is the source of truth for documents; seeds only bootstrap.
"""
import json
import logging
import re
from pathlib import Path

from . import config, db
from .drive import extract_folder_id

log = logging.getLogger(__name__)


def load_basetotal_snapshot() -> dict:
    """Load data/basetotal_snapshot.json -> {slug: dev_dict}."""
    data = db.load_json(config.BASETOTAL_SNAPSHOT)
    if not data:
        log.warning(f"BaseTotal snapshot not found at {config.BASETOTAL_SNAPSHOT}")
        return {}
    devs = data.get("developments", {})
    out = {}
    for key, dev in devs.items():
        slug = db.slugify(dev.get("name") or key)
        out[slug] = {
            "slug": slug,
            "name": dev.get("name") or key,
            "location": dev.get("location"),
            "property_type": dev.get("type"),
            "delivery": dev.get("delivery"),
            "zone": dev.get("zone"),
            "marketer": dev.get("marketer"),
            "drive_url": dev.get("drive_url"),
            "drive_folder_id": extract_folder_id(dev.get("drive_url")),
            "source": "basetotal",
        }
    return out


def load_dev_data_seeds() -> dict:
    """Load dev_data/*.json -> {slug: dev_dict} with per-document links."""
    out = {}
    if not config.DEV_DATA_DIR.exists():
        log.warning(f"dev_data dir not found at {config.DEV_DATA_DIR}")
        return out

    for path in sorted(config.DEV_DATA_DIR.glob("*.json")):
        try:
            data = json.loads(path.read_text(encoding="utf-8"))
        except Exception as e:
            log.warning(f"Failed to parse {path.name}: {e}")
            continue
        name = data.get("development_name")
        if not name:
            continue
        slug = db.slugify(name)
        out[slug] = {
            "slug": slug,
            "name": name,
            "city": data.get("city"),
            "region": data.get("region"),
            "drive_url": data.get("drive_url"),
            "drive_folder_id": extract_folder_id(data.get("drive_url")),
            "doc_links": {
                k: v for k, v in data.items()
                if k.endswith("_url") and v and "drive.google.com" in str(v)
            },
            "source": "dev_data",
        }
    return out


def seed_catalog() -> dict:
    """Merge BaseTotal + dev_data into the catalog DB.

    Returns a summary dict {total, from_basetotal, from_dev_data, with_drive}.
    """
    basetotal = load_basetotal_snapshot()
    dev_data = load_dev_data_seeds()

    merged: dict[str, dict] = {}
    for slug, dev in basetotal.items():
        merged[slug] = dev
    for slug, dev in dev_data.items():
        if slug in merged:
            # dev_data overrides metadata where present.
            merged[slug].update({k: v for k, v in dev.items() if v})
            merged[slug]["source"] = "basetotal+dev_data"
        else:
            merged[slug] = dev

    with_drive = 0
    for slug, dev in merged.items():
        if dev.get("drive_url") or dev.get("drive_folder_id"):
            with_drive += 1
        db.upsert_development(dev)

    return {
        "total": len(merged),
        "from_basetotal": len(basetotal),
        "from_dev_data": len(dev_data),
        "with_drive": with_drive,
    }


def build_seed_index() -> dict:
    """Build data/seed_index.json — a lightweight lookup for the crawler."""
    basetotal = load_basetotal_snapshot()
    dev_data = load_dev_data_seeds()
    index = {}
    for slug, dev in basetotal.items():
        index[slug] = {
            "name": dev["name"],
            "drive_url": dev.get("drive_url"),
            "drive_folder_id": dev.get("drive_folder_id"),
        }
    for slug, dev in dev_data.items():
        if slug in index:
            index[slug]["doc_links"] = dev.get("doc_links", {})
        else:
            index[slug] = {
                "name": dev["name"],
                "drive_url": dev.get("drive_url"),
                "drive_folder_id": dev.get("drive_folder_id"),
                "doc_links": dev.get("doc_links", {}),
            }
    db.save_json(config.SEED_INDEX_FILE, index)
    return index