"""
lib/webflow_client.py — Shared Webflow API wrapper.

Re-exports from webflow.webflow_sync (imported, not rewritten):
    create_session_with_retries
    get_locales_automatically
    get_webflow_field_details_map

New functions:
    get_all_items        — paginate through all items
    get_item             — fetch single item
    patch_item           — PATCH field_data, loop over locales
    delete_item          — delete/archive an item
    map_qdrant_key_to_webflow_slug — map Qdrant keys to Webflow slugs
"""

import logging
from typing import Optional

# Re-exported from webflow_sync.py (DO NOT REWRITE)
from webflow.webflow_sync import (
    create_session_with_retries,
    get_locales_automatically,
    get_webflow_field_details_map,
)

WEBFLOW_API_BASE_URL = "https://api.webflow.com/v2"

logger = logging.getLogger(__name__)


def get_all_items(session, collection_id: str) -> dict[str, dict]:
    """Paginate through all items. Returns {item_id: item}."""
    url = f"{WEBFLOW_API_BASE_URL}/collections/{collection_id}/items"
    items = {}
    offset = 0
    while True:
        try:
            res = session.get(url, params={"offset": offset, "limit": 100})
            res.raise_for_status()
            data = res.json()
            for item in data.get("items", []):
                items[item["id"]] = item

            pagination = data.get("pagination", {})
            total = pagination.get("total", 0)
            fetched = offset + len(data.get("items", []))
            if total <= fetched:
                break
            offset += len(data.get("items", []))
        except Exception as e:
            logger.error(f"Error fetching Webflow items at offset {offset}: {e}")
            break
    logger.info(f"Fetched {len(items)} Webflow items from collection {collection_id}")
    return items


def get_item(session, collection_id: str, item_id: str) -> Optional[dict]:
    """Fetch a single Webflow item by ID. Returns None on failure."""
    url = f"{WEBFLOW_API_BASE_URL}/collections/{collection_id}/items/{item_id}"
    try:
        res = session.get(url)
        res.raise_for_status()
        return res.json()
    except Exception as e:
        logger.error(f"Failed to fetch Webflow item {item_id}: {e}")
        return None


def patch_item(
    session,
    collection_id: str,
    item_id: str,
    field_data: dict,
    cms_locale_ids: Optional[list] = None,
) -> Optional[dict]:
    """PATCH field_data to a Webflow item.

    If cms_locale_ids is provided, loops and patches each locale.
    This IS the light sync — no images, no sub-collections, no Gemini.
    """
    url = f"{WEBFLOW_API_BASE_URL}/collections/{collection_id}/items/{item_id}"
    locales_to_patch = cms_locale_ids if cms_locale_ids else [None]
    last_result = None
    for loc_id in locales_to_patch:
        try:
            payload = {
                "isArchived": False,
                "isDraft": False,
                "fieldData": field_data,
            }
            if loc_id:
                payload["cmsLocaleId"] = loc_id
            res = session.patch(url, json=payload)
            res.raise_for_status()
            last_result = res.json()
            logger.info(
                f"Patched Webflow item {item_id} (locale: {loc_id or 'primary'}): "
                f"{list(field_data.keys())}"
            )
        except Exception as e:
            logger.error(
                f"Failed to patch Webflow item {item_id} (locale: {loc_id}): {e}"
            )
    return last_result


def delete_item(session, collection_id: str, item_id: str) -> bool:
    """Delete/archive an item in Webflow. Returns True on success."""
    url = f"{WEBFLOW_API_BASE_URL}/collections/{collection_id}/items/{item_id}"
    try:
        res = session.delete(url)
        res.raise_for_status()
        logger.info(f"Deleted Webflow item {item_id}")
        return True
    except Exception as e:
        logger.error(f"Failed to delete Webflow item {item_id}: {e}")
        return False


def map_qdrant_key_to_webflow_slug(qdrant_key: str, schema: dict) -> Optional[str]:
    """Given a Qdrant key like 'q_price_usd_min', return the Webflow field slug.

    Handles known overrides for keys that don't match the default convention of
    replacing underscores with spaces and looking up displayName case-insensitively.
    """
    # Known overrides: Qdrant key -> Webflow displayName substring (case-insensitive)
    overrides = {
        "q_price_usd_min": "default_price_min",
        "q_price_usd_max": "default_price_max",
        "delivery": "delivery_date",
        "amenities_list": "amenities search text",
    }

    search_term = overrides.get(qdrant_key)
    if search_term is None:
        # Default: replace underscores with spaces, lowercase
        search_term = qdrant_key.replace("_", " ").lower()

    # Search schema by displayName (case-insensitive contains)
    for display_name, info in schema.items():
        if search_term in display_name.lower():
            return info.get("slug")

    logger.warning(f"No Webflow slug found for Qdrant key '{qdrant_key}' (searched for '{search_term}')")
    return None
