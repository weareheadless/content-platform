"""Repair CMS RichText values written in the MCP's typed wrapper format.

Webflow's public v2 CMS API expects RichText fieldData values as raw HTML
strings. The Webflow MCP update tool currently persists its typed wrapper
({"type": "rich-text", "value": "..."}) literally, leaving the published
Collection List RichText bindings empty. This script unwraps only the two
Properties widget records and their English/Spanish locale variants.

Dry run (default):
    python scripts/fix_properties_widget_richtext.py

Apply the raw-string normalization (does not publish the site or CMS items):
    python scripts/fix_properties_widget_richtext.py --apply
"""

from __future__ import annotations

import argparse
import os
from pathlib import Path

import requests
from dotenv import load_dotenv


ROOT = Path(__file__).resolve().parents[1]
load_dotenv(ROOT / ".env")

API_BASE = "https://api.webflow.com/v2"
SITE_ID = "686dd0040aa32faae15482d1"
WIDGETS_COLLECTION_ID = "6944143edb1b20f99fa8d5ea"
LOCALES = {
    "English": "686dd0050aa32faae1548317",
    "Spanish": "698ba3bd41a34267b5d685ad",
}
WIDGET_ITEMS = {
    "Properties Market Intelligence": "6945c2456a825e1aef795e30",
    "Sidebar Market Depth": "6945faaa1ad2dfec4c248c35",
}


def api_session() -> requests.Session:
    token = os.getenv("WEBFLOW_API_KEY")
    if not token:
        raise SystemExit("WEBFLOW_API_KEY is not configured in the project environment.")
    session = requests.Session()
    session.headers.update({
        "Authorization": f"Bearer {token}",
        "accept": "application/json",
        "content-type": "application/json",
    })
    return session


def get_item(session: requests.Session, item_id: str, locale_id: str) -> dict:
    response = session.get(
        f"{API_BASE}/collections/{WIDGETS_COLLECTION_ID}/items/{item_id}",
        params={"cmsLocaleId": locale_id},
        timeout=30,
    )
    response.raise_for_status()
    return response.json()


def rich_text_value(item: dict) -> tuple[str, str]:
    value = item.get("fieldData", {}).get("html-content")
    if isinstance(value, str):
        return "raw-string", value
    if isinstance(value, dict) and value.get("type") == "rich-text" and isinstance(value.get("value"), str):
        return "typed-wrapper", value["value"]
    raise ValueError("html-content is neither a raw RichText string nor a rich-text typed wrapper")


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--apply", action="store_true", help="Patch typed RichText fields to raw HTML strings")
    args = parser.parse_args()
    session = api_session()

    for item_name, item_id in WIDGET_ITEMS.items():
        for locale_name, locale_id in LOCALES.items():
            item = get_item(session, item_id, locale_id)
            value_type, html = rich_text_value(item)
            status = f"isDraft={item.get('isDraft')} lastPublished={item.get('lastPublished')}"
            if value_type == "raw-string":
                print(f"{item_name} [{locale_name}]: already raw HTML ({len(html)} chars); {status}")
                continue
            if not args.apply:
                print(f"{item_name} [{locale_name}]: would unwrap RichText value ({len(html)} chars); {status}")
                continue

            payload = {
                "cmsLocaleId": locale_id,
                "fieldData": {"html-content": html},
            }
            response = session.patch(
                f"{API_BASE}/collections/{WIDGETS_COLLECTION_ID}/items/{item_id}",
                json=payload,
                timeout=30,
            )
            response.raise_for_status()
            verified = get_item(session, item_id, locale_id)
            verified_type, verified_html = rich_text_value(verified)
            if verified_type != "raw-string" or verified_html != html:
                raise RuntimeError(f"{item_name} [{locale_name}] did not round-trip as raw HTML")
            print(f"{item_name} [{locale_name}]: repaired raw RichText ({len(html)} chars); {status}")

    return 0


if __name__ == "__main__":
    raise SystemExit(main())
